"""Run model-selected evidence requests and calculations, with failures local to each node."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import re
import time

from . import functions, methods, review
from .market import METRICS, REASONS
from .scope import QUARTERS
from finresearch.contracts.metrics import stable_sha256

REASONS.update(BAD_FUNCTION='函数需使用允许的查询或四则运算', BASE='基数非正，不计算增长率',
               UNSUPPORTED_SEARCH='该渠道不支持本题的关键词搜索，未执行检索',
               UNITS='单位或明细口径不可合并', BAD_REF='引用与本次可核对的资料不匹配', BAD_PLAN='未识别该取材动作',
               NO_PRODUCT_CELL='未在截止日前的年报中核实该分产品列')


def display(p):
    if p['api']=='cb_daily':
        return f"{Decimal(p['value']):.3f} 元"
    if p['api']=='material_text':
        return f"{p['document']} · 第 {p['row']} 行"
    if p['api']=='web':
        if p.get('page') and p.get('lines'):
            return f"{p['publisher']} · 第 {p['page']} 页第 {p['lines'][0]}–{p['lines'][1]} 行"
        return p['publisher']+' · 第 '+str(p['row'])+' 段'
    if p['api'] == 'filing':
        return f"{p['period'][:4]} 年报第 {p['row']} 页"
    if p['api'] in ('dividend','adj_factor','fx_daily'):
        return f"{p['value']} {p['unit']}".strip()
    if p['field']=='cnh_mid':
        return f"{Decimal(p['value']):.5f} {p['unit']}"
    try:
        n = Decimal(p['value'])
    except InvalidOperation:
        return p['value']
    if p['unit']=='家':
        return f'{int(n)} 家'
    if p['unit'] == '元' and abs(n) >= 1000000:
        return f'{n/100000000:.2f} 亿元'
    return f"{n:,.2f} {p['unit']}".strip()


def remember(state, node, proof):
    key = proof.get('dedup') or stable_sha256(proof)
    facts = state['proofs']
    rid = next((i for i,p in facts.items() if p['key'] == key), None)
    if not rid:
        timing=state.get('timing',{})
        if 'created' in timing and 'firstProofMs' not in timing:
            timing['firstProofMs']=round((time.time()-timing['created'])*1000)
        rid = 'S' + str(len(facts)+1)
        facts[rid] = {**proof, 'display':display(proof), 'key':key, 'nodes':[]}
    return attach(state,node,rid)


def attach(state,node,rid):
    refs = state['nodes'][node]['refs']
    if rid not in refs:
        invalidate(state['nodes'],node)
        refs.append(rid)
        state['proofs'][rid]['nodes'].append(node)
    return rid


def invalidate(nodes,node):
    seen=set()
    while node in nodes and node not in seen:
        seen.add(node)
        nodes[node].update(conclusion='',adopted=[],inherited=[])
        node=nodes[node].get('parent')


def child_results(state,node):
    return {k:v for k,v in state['nodes'].items() if v.get('parent')==node}


def inherited(state,node,requested=()):
    """An explicit citation can follow a continuous chain of accepted conclusions."""
    children=review.children_of(state['nodes'])
    refs={}
    stack=[node]
    seen=set()
    while stack:
        parent=stack.pop()
        if parent in seen:
            continue
        seen.add(parent)
        for key in children.get(parent,()):
            adopted=state['nodes'][key]['adopted']
            for ref in adopted:
                if (parent==node or ref in requested) and not state['proofs'][ref].get('disputed'):
                    refs[ref]=None
            if requested and adopted:
                stack.append(key)
    return list(refs)


def compare(state, node, reader=None):
    from .annual import adjusted
    facts = state['proofs']
    groups = {}
    for rid in state['nodes'][node]['refs']:
        p = facts[rid]
        if (p['api'] not in METRICS and p['api']!='filing_cell') or p['api'] == 'index_member_all' or p.get('disputed'):
            continue
        if p.get('comparisonOnly'):
            continue
        group = tuple(p.get(k) for k in ('company','field','category','item','unit','basis'))
        groups.setdefault(group, {})[p['period']] = rid
    for rows in groups.values():
        periods = sorted(rows)
        if len(periods) < 2:
            continue
        daily = facts[rows[periods[0]]]['api'] == 'daily'
        pairs=[]
        if daily:
            pairs.append((periods[0],periods[-1],'区间涨跌幅'))
        else:
            for last in periods:
                year=int(last[:4])
                prior=str(year-1)+last[4:]
                if prior in rows:
                    pairs.append((prior,last,'同比'))
                if facts[rows[last]].get('basis') in ('单季','期末'):
                    q=QUARTERS.index(last[4:])
                    previous=str(year-int(q==0))+QUARTERS[q-1]
                    if previous in rows:
                        pairs.append((previous,last,'环比'))
        for first, last, comparison in pairs:
            before, after = facts[rows[first]], facts[rows[last]]
            prior=rows[first]
            if reader and comparison=='同比' and (replacement:=adjusted(reader,after,before)):
                prior=remember(state,node,dict(replacement,comparisonOnly=True))
                before=facts[prior]
            a, b = Decimal(before['value']), Decimal(after['value'])
            base = dict(api='formula', company=after['company'], field=after['field'],
                        period=first+'–'+last, inputs=dict(before=prior, after=rows[last]),
                        item=after.get('item',''), version=functions.VERSION)
            if before.get('cell',{}).get('original'):
                base['basis']='按本期年报追溯调整后基数'
            prefix=comparison if after.get('basis') else ''
            remember(state, node, dict(base, label=after['label']+prefix+'变化额', formula='after - before',
                                       value=str(b-a), unit=after['unit']))
            if a > 0:
                remember(state, node, dict(base, label=after['label']+comparison,
                                           formula='(after - before) / before * 100', value=str((b-a)/a*100), unit='%'))


def peers(reader,node,company):
    book=reader.book
    question=book.study['question']
    if not re.search('同业|同行|竞争|对手|行业|可比|竞品',question):
        raise ValueError('WRONG_SCOPE')
    if book.study['historical']:
        raise ValueError('UNDATED')
    fields='ts_code,name,l3_code,l3_name,in_date,out_date'
    code=company['code']
    source=book.read('index_member_all',dict(ts_code=code,is_new='Y'),fields,node)
    own=[r for r in source['rows'] if r['ts_code']==code and not r.get('out_date')]
    if len(own)!=1:
        raise ValueError(source['status'] if source['status']!='OK' else 'NO_MATCH')
    sector=own[0]['l3_code']
    result=book.read('index_member_all',dict(l3_code=sector,is_new='Y'),fields,node)
    if result['status']!='OK':
        raise ValueError(result['status'])
    cutoff=book.study['asOf'].replace('-','')
    candidates=book.state.setdefault('peers',{})
    for r in result['rows']:
        if (r['l3_code']==sector and r['ts_code']!=code and not r.get('out_date')
                and r.get('in_date') and r['in_date']<=cutoff):
            candidates[r['ts_code']]=dict(code=r['ts_code'],name=r['name'],issuer=r['name'],
                industry=r['l3_name'],origin=code,reason='当前申万三级行业成员，仅作产品核对候选')
    return [],[] if candidates else ['NO_MATCH']


def source_action(reader,desk,node,action):
    from . import documents, web_material
    kind=action['op']
    state=reader.state
    company=next((c for c in state['resolution']['companies'] if c['code']==action.get('ts_code')),None)
    if kind=='search' and not company:
        company=state.get('peers',{}).get(action.get('ts_code'))
    if kind=='search' and not action.get('ts_code') and not action.get('channel'):
        raise ValueError('BAD_QUERY' if 'tavily' in reader.book.study['discovery'].get('publicSources',[]) else 'SEARCH_DISABLED')
    if kind=='search' and not company and not action.get('ts_code'):
        web_material.check_channel(reader.book.study,state,action.get('channel','issuer_sites'))
    if kind=='search' and not action.get('ts_code') and action.get('channel') in ('web','nbs'):
        company=dict(code='公共主题',name='')
    if kind!='open' and not company:
        raise ValueError('WRONG_SCOPE')
    if kind=='document':
        if not reader.book.study['discovery'].get('publicSources') and reader.book.study['sourceMode']=='public':
            raise ValueError('UNSUPPORTED')
        proofs=documents.document(reader,desk,node,action,company)
    else:
        if reader.book.study['sourceMode']!='public':
            raise ValueError('LOCAL')
        if kind=='peers':
            return peers(reader,node,company)
        if kind=='search':
            ids=web_material.find(reader,node,company,action)
            reader.matches=ids
            return [],[] if ids else ['NO_RESULTS' if action.get('channel') in ('web','nbs') else 'NO_MATCH']
        proofs=web_material.open_result(reader,node,action)
    refs=[remember(state,node,p) for p in proofs]
    if any(p['api']=='filing_cell' for p in proofs):
        compare(state,node,reader)
    return refs,[] if proofs else ['NO_MATCH']


def merge_leaf(state,node,source):
    """Merge duplicate siblings without transferring the old judgment or losing its audit trail."""
    nodes=state['nodes']
    target=nodes[node]
    if (source not in nodes or node==source or child_results(state,source) or child_results(state,node)
            or nodes[source].get('parent')!=target.get('parent')):
        raise ValueError('BAD_PLAN')
    old=nodes.pop(source)
    state.setdefault('merged',{})[source]=dict(into=node,previous=old,round=state['round'])
    invalidate(nodes,node)
    for rid in old['refs']:
        proof=state['proofs'][rid]
        proof['nodes']=[k for k in proof['nodes'] if k!=source]
        attach(state,node,rid)
    for candidate in state.get('candidates',{}).values():
        if candidate['node']==source:
            candidate['node']=node
    for a in state['actions']:
        if a['node']==source:
            a.setdefault('originalNode',source)
            a['node']=node
    target.setdefault('mergedTitles',[]).append(old['title'])
    target.setdefault('missing',{}).update(old.get('missing',{}))
    if old.get('gap'):
        target['gap']='。'.join(filter(None,(target.get('gap'),old['gap'])))
    return list(old['refs']),list(old['issues'])


def peer_cells(state,node):
    """Share only verified cells from a local comparison, never unadopted child results."""
    nodes=state['nodes']
    parent=nodes[node].get('parent')
    if parent not in nodes:
        return set()
    refs=set(nodes[parent]['refs'])
    for key,n in child_results(state,parent).items():
        if key!=node:
            refs.update(n['refs'])
    # For synthesis, allow only the identifiers actually adopted by completed siblings.
    approved=set()
    for key in state.get('agenda',{}).get('integrate',{}).get(node,[]):
        if key in nodes and nodes[key].get('parent')==parent and key in review.completed(nodes):
            approved.update(r for r in nodes[key]['adopted'] if not state['proofs'][r].get('disputed'))
    # A follow-up may need the row that triggered it in the preceding level.
    grandparent=nodes[parent].get('parent')
    if grandparent in nodes:
        triggers=set(nodes[node].get('basedOn',[]))
        for branch in child_results(state,grandparent).values():
            refs.update(triggers.intersection(branch['refs']))
    from .series import SERIES
    facts=state['proofs']
    def comparable(p):
        return p['api'] in SERIES or p['api'] in ('material_cell','nbs','chinabond')
    def shareable(p):
        if p.get('disputed'):
            return False
        if comparable(p) or p.get('attribution'):
            return True
        return (p['api']=='formula' and p.get('inputs') and
                all(comparable(facts[r]) and not facts[r].get('disputed') for r in p['inputs'].values()))
    return approved | {r for r in refs if shareable(facts[r])}


def shared_observations(state,node,requested,delivered):
    """Allow explicit citations across branches of the same tree, never up from a child."""
    if not delivered or not state.get('history'):
        return set()
    nodes=state['nodes']
    def path(key):
        while key in nodes:
            yield key
            key=nodes[key].get('parent')
    target=list(path(node))
    if len(target)<2:
        return set()
    turn=state['history'][-1]
    visible=set(turn.get('rawFacts',()))|set(turn.get('summaryFacts',()))|set(turn.get('handoffRefs',()))
    blocked={r for item in nodes.values() for r in item.get('unreviewed',())}
    allowed=set()
    for r in requested:
        if not isinstance(r,str) or r not in delivered or r not in visible or r in blocked:
            continue
        proof=state['proofs'].get(r)
        if not proof or proof.get('disputed') or proof.get('comparisonOnly'):
            continue
        if any(k in blocked or state['proofs'][k].get('disputed') for k in proof.get('inputs',{}).values()):
            continue
        for owner in proof['nodes']:
            origin=list(path(owner))
            if origin and origin[-1]==target[-1] and node not in origin and owner not in target:
                allowed.add(r)
                break
    return allowed


def relative_outlook(state,node,action):
    """Keep a separately sourced comparison local to its judgment."""
    from .signals import curve_data_only
    relative=action.get('relative')
    text=action['text']
    if not isinstance(relative,dict):
        return text
    selected=set(action['refs'])
    basis=relative.get('basis')
    if not isinstance(basis,list) or not all(isinstance(r,str) and r in selected for r in basis):
        basis=[]
    if basis and curve_data_only(state['proofs'],basis):
        basis=[]
    def part(key):
        value=relative.get(key)
        if isinstance(value,str) and set(re.findall(r'\{(S\d+)\}',value))<=selected:
            return value.strip()
        return ''
    scenario=part('scenario')
    view=part('view') if basis and scenario else ''
    if state.get('history'):
        state['history'][-1].setdefault('relative',{})[node]=dict(
            mode='supported' if view else 'conditional',basis=basis if view else [])
    return text+view+(scenario or '现有资料还不足以判断相对走势。')


def run_action(book, node, action, reader, desk, *, previous=(), delivered=None):
    state = book.state
    kind = action.get('op')
    if kind=='merge':
        return merge_leaf(state,node,action.get('from'))
    if kind=='reuse':
        refs=action.get('refs')
        if not isinstance(refs,list) or not refs or any(r not in state['proofs'] or state['proofs'][r].get('disputed') for r in refs):
            raise ValueError('BAD_REF')
        # Reuse cannot bypass the acceptance step by copying a child's observations up.
        direct=state['nodes'][node]['refs']
        accepted=inherited(state,node,refs)
        borrowed=[]
        for rid in dict.fromkeys(refs):
            if rid in direct or rid in accepted:
                continue
            for owner in state['proofs'][rid]['nodes']:
                parent=state['nodes'][owner].get('parent')
                while parent in state['nodes']:
                    if parent==node:
                        raise ValueError('BAD_REF')
                    parent=state['nodes'][parent].get('parent')
            borrowed.append(rid)
        for rid in borrowed:
            attach(state,node,rid)
        return list(dict.fromkeys(refs)),[]
    if kind=='material':
        from .materials import source
        return [remember(state,node,p) for p in source(book,action)],[]
    if kind=='performance' or (kind=='query' and action.get('api')=='daily' and action.get('fields')=='close'
            and not {'trade_date','period','periods','start_date','end_date'}.intersection(action)
            and re.search('送股|分红|持有回报|持有收益|送转|除权|复权回报|估值|跑赢',book.study['question'])):
        from .performance import collect
        return collect(book,node,action)
    if kind=='scenario':
        from .series import scenario
        return scenario(state,node,book.study['question'])
    if kind in ('series','query') and action.get('api') in ('cb_daily','cb_rate','cb_basic'):
        from .bonds import collect
        return collect(book,node,action,reader)
    if kind=='series' or (kind=='query' and action.get('api') in ('sge_daily','cn_pmi','cn_cpi','yc_cb')):
        from .series import collect
        return collect(book,node,action,reader)
    if kind=='panel':
        from .industry import panel
        return panel(book,node,action,reader)
    if kind == 'query':
        requests = [{k:v for k,v in action.items() if k not in ('op','node','purpose')}]
    elif kind == 'fetch':
        requests = functions.queries(action['code'], action['args'])
    elif kind == 'compute':
        inputs = action['inputs']
        if not all(r in state['proofs'] and not state['proofs'][r].get('disputed') for r in inputs.values()):
            raise ValueError('BAD_REF')
        sources = [state['proofs'][r] for r in inputs.values()]
        try:
            result = functions.calculate(action['code'], inputs, state['proofs'])
        except (ValueError,SyntaxError) as exc:
            if isinstance(exc,SyntaxError) or str(exc)=='LIMIT':
                raise ValueError('BAD_FUNCTION') from exc
            raise
        if action.get('unit') == '%' and not result['unit']:
            result['unit'] = '%'
        result.update(api='formula', field='custom', label=action['label'],
                      company='、'.join(dict.fromkeys(p['company'] for p in sources)),
                      period=' / '.join(dict.fromkeys(p['period'] for p in sources)))
        return [remember(state,node,result)], []
    elif kind in ('document','search','open','peers'):
        start = time.monotonic()
        try:
            return source_action(reader,desk,node,action)
        finally:
            state['timing']['documentMs'] += round((time.monotonic()-start)*1000)
    elif kind=='gap':
        detail=action.get('text')
        if not isinstance(detail,str) or not 1<=len(detail.strip())<=240:
            raise ValueError('BAD_QUERY')
        target=state['nodes'][node]
        if target.get('gap')!=detail.strip():
            invalidate(state['nodes'],target.get('parent'))
        target['gap']=detail.strip()
        return [],['GAP']
    elif kind == 'conclude':
        target = state['nodes'][node]
        children=child_results(state,node)
        if children and not children.keys()<=review.completed(state['nodes']):
            raise ValueError('AWAIT_CHILD')
        if not isinstance(action.get('refs'),list) or not action['refs']:
            raise ValueError('BAD_REF')
        owned=set(target['refs']+inherited(state,node,action['refs']))
        available=owned|peer_cells(state,node)|shared_observations(state,node,action['refs'],delivered)
        # A new child may address the very passage its parent just showed the model.
        # Only the explicit trigger can travel down. Upward transfer still needs adoption.
        parent=target.get('parent')
        if parent in state['nodes'] and target.get('basedOn') and state.get('history'):
            visible=state['history'][-1].get('rawFacts',[])
            available.update(set(target['basedOn']).intersection(state['nodes'][parent]['refs'],visible))
        if (not isinstance(action.get('text'),str) or not action['text'].strip() or
                any(r not in available or state['proofs'][r].get('disputed')
                                           for r in action['refs'])):
            raise ValueError('BAD_REF')
        slots=set(re.findall(r'\{(S\d+)\}',action['text']))
        if not slots.issubset(action['refs']):
            raise ValueError('BAD_REF')
        # Later execution of the read does not put its result into this model reply.
        pending=review.unseen(state,node,previous,delivered,slots)
        if pending:
            target['unreviewed']=pending
            target['provisional']=dict(text=action['text'],refs=action['refs'])
            return [],[]
        for ref in action['refs']:
            if ref not in owned:
                attach(state,node,ref)
        text=relative_outlook(state,node,action)
        if target['conclusion']!=text or set(target['adopted'])!=set(action['refs']):
            invalidate(state['nodes'],target.get('parent'))
        target.update(conclusion=text, adopted=action['refs'])
        target['issues']=[i for i in target['issues'] if i not in ('AWAIT_CHILD','BAD_REF')]
        return action['refs'], []
    else:
        raise ValueError('BAD_PLAN')
    # A query embedded in fetch has exactly the same period semantics as a direct
    # query. Apply the batch limit after expansion and before the first read.
    expanded=[]
    for q in requests:
        if 'periods' in q:
            periods=q.pop('periods')
            if not isinstance(periods,list) or not periods or 'period' in q:
                raise ValueError('BAD_QUERY')
            if len(expanded)+len(periods)>24:
                raise ValueError('LIMIT')
            expanded.extend(dict(q,period=p) for p in periods)
        else:
            expanded.append(q)
    if not 0 < len(expanded) <= 24:
        raise ValueError('LIMIT')
    refs, issues, batch = [], [], []
    for q in expanded:
        try:
            batch.append(book.prepare(**q))
        except (KeyError, TypeError, ValueError) as e:
            reason = str(e) if str(e) in REASONS else 'BAD_QUERY'
            issues.append(reason)
    # Start a single probe before parallelizing the remaining periods of a new endpoint.
    def read(q):
        return q,book.execute(q, node)
    def consume(payload):
        (api,params,_,metrics),result = payload
        proofs, errors = result
        if errors:
            missing = [f for f in metrics if not any(p['field']==f for p in proofs)]
            if missing and api in ('income','cashflow') and not set(errors).intersection({'CONFLICT','STOP'}):
                from .annual import checked_cells
                cells=checked_cells(reader,params['ts_code'],params['period'],missing,observations)
                proofs.extend(cells)
                missing=[f for f in missing if not any(p['field']==f for p in cells)]
                if cells and not missing:
                    errors=[]
            if missing:
                target = state['nodes'][node]
                when = (params.get('period') or '')[:8 if book.study['time'].get('statements') else 4] or '–'.join(
                    params[k] for k in ('start_date','end_date') if k in params)
                for field in missing:
                    label = ' '.join(filter(None,[params['ts_code'],when,METRICS[api][field]]))
                    target.setdefault('missing',{})[label] = errors
        refs.extend(remember(state,node,p) for p in proofs)
        issues.extend(errors)
    initial=len(state['nodes'][node]['refs'])
    # Historical main-business rows have no verifiable release date. Read the dated
    # filing directly instead of spending a request on an unusable API response.
    def product(q):
        api,params,_,_=q
        return (api=='fina_mainbz' and params['type']=='P' and params['period'].endswith('1231')
                and (book.study['sourceMode']=='local' or 'cninfo' in book.study['discovery'].get('publicSources',())))
    filings=[]
    if book.study.get('historical') or book.study['sourceMode']=='local':
        filings=[q for q in batch if product(q)]
        batch=[q for q in batch if not product(q)]
    if batch:
        results=[read(batch[0])]
        if len(batch) > 1:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results.extend(pool.map(read,batch[1:]))
        observations=[*state['proofs'].values(),*(p for _,(rows,_) in results for p in rows)]
        for q,(rows,errors) in results:
            if product(q) and not rows and errors and set(errors)<={'NO_ROW','EMPTY','DENIED','UNDATED','LOCAL'}:
                filings.append(q)
            else:
                consume((q,(rows,errors)))
    if filings:
        found,errors=product_reads(reader,desk,node,filings)
        refs.extend(found)
        issues.extend(errors)
    if len(state['nodes'][node]['refs'])!=initial:
        compare(state, node, reader)
    return refs, list(dict.fromkeys(issues))


def product_reads(reader,desk,node,requests):
    from .documents import reconcile
    state=reader.state
    target=state['nodes'][node]
    wanted={}
    for _,params,_,fields in requests:
        wanted.setdefault((params['ts_code'],params['period']),set()).update(fields)
    def available(code,period):
        cells={rid:p['field'] for rid in target['refs'] if (p:=state['proofs'][rid])['api']=='filing_cell'
               and p.get('category')=='P' and p['company']==code and p['period']==period and not p.get('disputed')}
        if 'bz_profit' in wanted[code,period]:
            from .product_tables import gross_profit
            for proof in gross_profit(state['proofs'],cells):
                cells[remember(state,node,proof)]='bz_profit'
        return cells
    refs,issues=[],[]
    for code,period in sorted(wanted,reverse=True):
        fields=wanted[code,period]
        reason='NO_PRODUCT_CELL'
        if reader.book.stopped():
            return refs,issues+['STOP']
        if fields-set(available(code,period).values()):
            action=dict(op='document',year=int(period[:4]),ts_code=code,keywords=['分产品','产品收入'])
            try:
                passages,errors=source_action(reader,desk,node,action)
                refs.extend(passages)
                if errors:
                    reason=errors[0]
                else:
                    reconcile(state,requested_periods=wanted)
            except (OSError,ValueError) as exc:
                reason=str(exc) if str(exc) in REASONS else 'NO_PRODUCT_CELL'
        cells=available(code,period)
        refs.extend(r for r,f in cells.items() if f in fields)
        for field in sorted(fields-set(cells.values())):
            label=' '.join((code,period[:4],METRICS['fina_mainbz'][field]))
            target.setdefault('missing',{})[label]=[reason]
            issues.append(reason)
    return list(dict.fromkeys(refs)),issues


def close_annual_gaps(state):
    """A later disclosure supersedes a failed lookup only for its exact annual metric."""
    from .annual import FIELDS
    for target in state['nodes'].values():
        missing=target.get('missing')
        if not missing:
            continue
        resolved=set()
        for rid in target['refs']:
            p=state['proofs'][rid]
            if (p['api']!='filing_cell' or p.get('disputed')
                    or p.get('comparisonOnly') or not p['period'].endswith('1231')):
                continue
            if p['field'] in FIELDS:
                metric=FIELDS[p['field']][1]
            elif p.get('category')=='P' and p['field'] in METRICS['fina_mainbz']:
                metric=METRICS['fina_mainbz'][p['field']]
            else:
                continue
            label=' '.join((p['company'],p['period'][:4],metric))
            if label in missing and 'CONFLICT' not in missing[label]:
                resolved.update(missing.pop(label))
        for issues in missing.values():
            resolved.difference_update(issues)
        if resolved:
            target['issues']=[i for i in target['issues'] if i not in resolved]


def limitations(node):
    details = node.get('missing',{})
    result = [label+'，'+'、'.join(REASONS.get(i,i) for i in errors) for label,errors in details.items()]
    reported = {e for errors in details.values() for e in errors}
    if node.get('gap'):
        result.append(node['gap'])
        reported.add('GAP')
    return result+[REASONS.get(code,code) for code in node['issues'] if code not in reported]


def reading_options(state):
    """Offer a newly discovered original or one alternate after a failed read."""
    leads=state.get('candidates',{})
    if not leads:
        return []
    reads={}
    for a in state['actions']:
        key=a['request'].get('id')
        if a['request'].get('op')=='open' and isinstance(key,str) and key in leads and leads[key]['node']==a['node']:
            reads.setdefault(key,a)
    options=[]
    for a in state['actions']:
        if a['request'].get('op')!='search':
            continue
        ids=[k for k in a.get('candidates',[]) if k in leads and not leads[k].get('revised')]
        tried=[reads[k] for k in ids if k in reads]
        if (not tried and a['round']==state['round']) or (
                len(tried)==1 and tried[0]['round']==state['round'] and
                set(tried[0]['issues']).intersection({'NO_ORIGINAL','SUMMARY_ONLY','NO_MATCH','UNVERIFIED','UNDATED','LATE'})):
            options.extend(k for k in ids if k not in reads)
    return list(dict.fromkeys(options))


def search_correction(book,node,action,issues):
    """One bounded, node-local correction. Never resubmit a failed request here."""
    from .web_material import search_channels
    state=book.state
    if not issues or any(node in h.get('corrections',{}) for h in state.get('history',())):
        return
    alternate={'NETWORK','TIMEOUT','DENIED','RATE_LIMIT','NO_RESULTS'}
    if not set(issues).intersection(alternate|{'UNSUPPORTED_SEARCH','SEARCH_DISABLED','BAD_QUERY'}):
        return
    if sum(not c['cached'] for c in book.calls)>=book.study['discovery']['maximumRequests']:
        return
    channels=search_channels(book.study,state)
    if set(issues).intersection(alternate):
        channels.pop(action.get('channel','issuer_sites'),None)
    if not action.get('ts_code'):
        channels={k:v for k,v in channels.items() if k in ('web','nbs')}
    if action.get('channel')=='web' and state['resolution'].get('kind') not in ('MACRO','BOND'):
        channels.pop('nbs',None)
    if channels:
        state.setdefault('corrections',{})[node]=dict(channels=list(channels),issue=issues[0],
                                                       failedChannel=action.get('channel'))
        state['nodes'][node]['correcting']=True


def previous_action(state,action):
    op=action.get('op')
    if op not in ('material','compute','document','open','search'):
        return None
    def key(request):
        if op in ('material','compute'):
            return {k:v for k,v in request.items() if k not in ('node','purpose')}
        return request
    wanted=key(action)
    return next((a for a in reversed(state['actions']) if a['request'].get('op')==op
                 and key(a['request'])==wanted),None)


def apply_actions(book, packet, desk, *, progress=None, delivered=None):
    from .public_read import PublicRead, retrieve
    from .documents import reconcile
    reader=PublicRead(book,desk.public_transport or retrieve)
    state = book.state
    previous_nodes = len(state['nodes'])
    for key in state.pop('corrections',{}):
        state['nodes'].get(key,{}).pop('correcting',None)
    requested=[]
    for item in (packet.get('nodes') or [])[:16]:
        if isinstance(item,dict) and re.fullmatch(r'[\w-]{1,50}', str(item.get('id',''))) and item.get('title'):
            parent = item.get('parent')
            key=str(item.get('id',''))
            if key in state.get('merged',{}):
                continue
            if key not in state['nodes'] and isinstance(parent,str):
                invalidate(state['nodes'],parent)
            n=state['nodes'].setdefault(key,dict(title=str(item['title']),check=str(item.get('check','')),
                       introduced=state['round'],position=len(state['nodes']),
                       parent=parent if isinstance(parent,str) else None,refs=[],issues=[],conclusion='',adopted=[]))
            for field in ('impact','weakens','reason','check'):
                if isinstance(item.get(field),str) and item[field].strip():
                    n[field]=item[field].strip()[:300]
            if isinstance(item.get('basedOn'),list):
                n['basedOn']=[r for r in item['basedOn'][:32] if isinstance(r,str) and r in state['proofs']
                              and not state['proofs'][r].get('disputed')]
            if isinstance(item.get('needs'),list):
                requested.extend(dict(a,node=key) for a in item['needs'][:8] if isinstance(a,dict) and a.get('op'))
    if not state['nodes']:
        state['nodes']['main'] = dict(title=book.study['question'],check='',refs=[],issues=[],conclusion='',adopted=[])
    nodes=state['nodes']
    def depth(k):
        seen=set()
        while k in nodes:
            if k in seen:
                nodes[k]['parent']=None
                break
            seen.add(k)
            k=nodes[k].get('parent')
        return len(seen)
    actions=[dict(a) for a in (packet.get('actions') or [])[:32] if isinstance(a,dict)]
    actions.extend(a for a in requested if a not in actions)
    actions=actions[:32]
    if state['round']==1 and state.get('history') and 'explain' in state['history'][-1].get('methods',()):
        methods.separate_checks(nodes,actions)
    levels={key:depth(key) for key in nodes}
    if progress and len(nodes)>previous_nodes:
        progress.accepted(nodes)
    # A curve request without a tenor covers only the maturities confirmed for this study.
    terms=state['resolution'].get('rate',{}).get('terms',[])
    if len(terms)>1:
        extra=32-len(actions)
        expanded=[]
        for action in actions:
            if (action.get('op') in ('series','query') and action.get('api')=='yc_cb'
                    and not any(k in action for k in ('term','curve_term','terms'))
                    and len(terms)-1<=extra):
                expanded.extend(dict(action,term=term) for term in terms)
                extra-=len(terms)-1
            else:
                expanded.append(action)
        actions=expanded
    actions.sort(key=lambda a: (1,-levels.get(str(a.get('node')),0)) if a.get('op')=='conclude' else (0,0))
    checked=False
    before=len(state['proofs'])
    previous_refs={k:set(n['refs']) for k,n in nodes.items()}
    for action in actions:
        if not isinstance(action, dict):
            continue
        node = str(action.get('node',''))
        op = action.get('op')
        phase = ('verify' if op=='conclude' else 'calculate' if op in ('compute','scenario')
                 else 'collect' if op in ('query','fetch','document','material','search','open','peers','panel','performance','series')
                 else None)
        if progress and phase and node in nodes:
            progress.working(node,phase)
        start = time.monotonic()
        first_call=len(book.calls)
        reader.matches=[]
        refs = []
        reused=False
        try:
            if node not in state['nodes']:
                raise ValueError('BAD_PLAN')
            if action.get('op')=='conclude' and not checked and len(state['proofs'])>before:
                reconcile(state)
                checked=True
            prior=previous_action(state,action)
            if (prior and op=='material' and prior['issues'] and
                    set(prior['issues'])<={'NO_ROW','EMPTY_TABLE','TOO_MANY_CELLS','BAD_TABLE','UNDATED','LATE'}):
                # These inputs are bound to an immutable file hash for this task.
                reused=True
                issues=prior['issues']
            elif prior is not None and not prior['issues'] and not any(state['proofs'][r].get('disputed') for r in prior['refs']):
                reused=True
                refs,issues=prior['refs'],[]
                for rid in refs:
                    attach(state,node,rid)
                reader.matches=prior.get('candidates',[])
            else:
                refs, issues = run_action(book,node,action,reader,desk,
                                          previous=previous_refs[node],delivered=delivered)
        except (ValueError, TypeError, KeyError, SyntaxError, ArithmeticError, RecursionError, OSError, AttributeError) as e:
            issues = [str(e) if str(e) in REASONS else 'BAD_QUERY']
        reads=book.calls[first_call:]
        state['actions'].append(dict(node=node, request=action, refs=refs, issues=issues,candidates=reader.matches,reused=reused,
            reads=[dict(api=r['api'],status=r['status'],cached=r['cached'],rows=r.get('count',0)) for r in reads],
            round=state['round'], version=functions.VERSION, milliseconds=round((time.monotonic()-start)*1000)))
        if node in state['nodes']:
            target = state['nodes'][node]
            if op=='conclude' and refs and target['conclusion']!=action.get('text'):
                state['actions'][-1]['acceptedText']=target['conclusion']
            if op=='search' and issues:
                search_correction(book,node,action,issues)
            if (not issues and (refs or reader.matches)) or op=='gap':
                state.get('corrections',{}).pop(node,None)
                target.pop('correcting',None)
            if not issues and (reader.matches or refs) and op in ('search','open','series','document'):
                target['issues']=[i for i in target['issues'] if i not in ('UNSUPPORTED_SEARCH','SEARCH_DISABLED')]
            if progress and phase:
                progress.working(node,'gap' if issues else 'collected' if phase=='collect' else 'checked')
            if not issues and refs and op in ('query','fetch','compute','document','material','open','series','scenario','panel','performance','reuse'):
                resolved={'BAD_QUERY','BAD_FUNCTION','BAD_PLAN'}
                if any(r not in previous_refs.get(node,()) for r in refs) and target.pop('gap',None):
                    resolved.add('GAP')
                if op=='material':
                    resolved.update({'NO_ROW','TOO_MANY_CELLS'})
                if action.get('op')=='compute':
                    resolved.update({'UNITS','BAD_REF'})
                if action.get('op') in ('document','open'):
                    resolved.update({'NO_MATCH','NO_ORIGINAL','SUMMARY_ONLY','NO_SITE','NO_RESULTS'})
                target['issues'] = [s for s in target['issues'] if s not in resolved]
            target['issues'] = list(dict.fromkeys(target['issues']+issues))
    if not checked and len(state['proofs'])>before:
        reconcile(state)
    if progress and len(nodes)<previous_nodes:
        progress.accepted(nodes)
    close_annual_gaps(state)
    for key,item in nodes.items():
        item['inherited']=inherited(state,key,item['adopted'])
    return packet.get('next') == 'write' and not any('AWAIT_CHILD' in t['issues'] for t in nodes.values())
