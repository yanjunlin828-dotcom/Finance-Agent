"""Deterministic completion over the candidate's already accepted question roots."""
import hashlib

from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded
from finresearch.workflow.evidence.context_adoption import closure
from finresearch.workflow.evidence.context_evidence import (
    _cells, _covered, _registry, _slice, covers, records_by_ref, ref_key, reviewed_source_cells)

COMPLETION = 'PROGRAM_COMPANY_ITEM_COMPLETION'
PROGRAM_ROOTS = 'PROGRAM_FROM_ADOPTED_ROOTS'
PROGRAM_SCHEMA_KEY = 'x-program-company-roots'


def can_program_company(packet, focus, registry):
    """Select only the reviewed, same-report disclosure handoff."""
    if (len(packet.spec.scope.companies) != 1 or packet.research_needs or packet.relations
            or 'children' in focus['input'] or not focus.get('other_item_roots')
            or any(r.ref.kind in {'PHENOMENON', 'JUDGMENT', 'GAP'} for r in packet.records)):
        return False
    parents = packet.spec.answer_requirements
    if len(parents) != 1 or parents[0].kind != 'DISCLOSURE_CONTEXT':
        return False
    roots = [row['summary'] for row in focus['other_item_roots']]
    if any(root['status'] not in {'ANSWERED', 'LIMITED'} or not root.get('source_ranges') for root in roots):
        return False
    evidence = [row for row in focus['input']['evidence'] if row['state'] == 'DELIVERED']
    if not any(row.get('required_ranges') for row in evidence):
        return False
    facets = [facet for r in registry.requirements for facet in r.facets]
    if not facets or any(f.scope_kind not in {'FACT', 'TABLE_CONTEXT'} for f in facets):
        return False
    documents = {(r.document_id, r.document_sha256, r.snapshot_id)
                 for facet in facets for alternative in facet.alternatives for r in alternative}
    used = [source for root in roots for source in root['source_ranges']]
    used.extend(source for row in evidence for source in row.get('required_ranges', ()))
    return bool(len(documents) == 1 and all(
        (r['document_id'], r['document_sha256'], r['snapshot_id']) in documents for r in used))


def supported_calculations(context, item_id, selected_refs, child_refs):
    """Carry only registered direct-child formulas over the same selected observations."""
    packet = context['canonical_packet']
    company = packet['company_id']
    if not selected_refs:
        return []
    requirement, = [row for row in context['registry']['requirements']
                    if (row['company_id'], row['item_id']) == (company, item_id)]
    slots = set(requirement['required_calculation_slots'])
    records = {k: r['payload'] for k, r in records_by_ref(packet).items()}
    selected = set(map(ref_key, selected_refs))
    observations = {k for k in closure(records, selected_refs) if k[2] == 'OBSERVATION'}
    delivered = set(map(ref_key, context['projection']['manifest']['record_refs']))
    result = {}
    for ref in child_refs:
        key = ref_key(ref)
        if key in selected or key not in delivered or ref['kind'] != 'CALCULATION':
            continue
        value = records[key]
        calc = value['calculation']
        if (value['slot'] not in slots or calc['status'] != 'VALID' or calc['value'] is None
                or calc['company_id'] != company):
            continue
        inputs = {k for k in closure(records, (ref,)) if k[2] == 'OBSERVATION'}
        if inputs and inputs <= observations:
            result[key] = ref
    return [result[k] for k in sorted(result)]


def _within(outer, inner):
    return (all(outer[k] == inner[k] for k in ('source_ref', 'document_id', 'document_sha256',
                'snapshot_id', 'pdf_page', 'locator_index'))
            and outer['start'] <= inner['start'] < inner['end'] <= outer['end'])


def validate_company_wire(decision):
    """Carry explicit lack of evidence across the company wire boundary."""
    from finresearch.workflow.choices.context_wire import validate_shape

    proposal = decision.get('proposal') if isinstance(decision, dict) else None
    mutations = proposal.get('mutations') if isinstance(proposal, dict) else None
    if not isinstance(mutations, list):
        return validate_shape(decision)
    gaps = {}
    for mutation in mutations:
        payload = mutation.get('payload') if isinstance(mutation, dict) else None
        if (isinstance(payload, dict) and mutation.get('operation') == 'CREATE'
                and isinstance(mutation.get('local_id'), str) and payload.get('kind') == 'GAP'
                and payload.get('status') in ('OPEN', 'LIMITED', 'WAITING')):
            gaps[mutation['local_id']] = payload
    for mutation in mutations:
        judgment = mutation.get('payload') if isinstance(mutation, dict) else None
        if (not isinstance(judgment, dict) or judgment.get('kind') != 'JUDGMENT'
                or judgment.get('claim_class') != 'MECHANISM_HYPOTHESIS'):
            continue
        qualifiers = judgment.get('qualifier_requirements')
        if not isinstance(qualifiers, list) or not all(
                isinstance(q, dict) and isinstance(q.get('reason_code'), str) for q in qualifiers):
            continue
        codes = {q['reason_code'] for q in qualifiers}
        refs = judgment.get('gap_refs')
        same_gap = False
        for ref in refs if isinstance(refs, list) else ():
            if (not isinstance(ref, dict) or not isinstance(ref.get('record_id'), str)
                    or ref.get('kind') != 'GAP' or type(ref.get('version')) is not int or ref['version'] != 1):
                continue
            gap = gaps.get(ref['record_id'])
            if gap and all(gap.get(k) == judgment.get(k) and judgment.get(k) is not None
                           for k in ('company_id', 'fiscal_year')):
                same_gap = True
                break
        if (same_gap and judgment.get('status') == 'QUALIFIED_SUPPORTED'
                and {'MISSING_EVIDENCE', 'UNVERIFIED_MECHANISM'} & codes):
            raise ValueError('未解决的机制缺证不能标为已有证据支持')
        if 'CONFLICT' in codes:
            continue
        if 'status' not in judgment and same_gap and 'MISSING_EVIDENCE' in codes:
            judgment['status'] = 'INSUFFICIENT'
        if (same_gap and judgment.get('status') in ('INSUFFICIENT', 'UNVERIFIABLE')
                and 'UNVERIFIED_MECHANISM' in codes and 'MISSING_EVIDENCE' not in codes):
            qualifiers.append(dict(reason_code='MISSING_EVIDENCE',
                                   detail='现有证据不足以证明该判断所述机制。', refs=[]))
    return validate_shape(decision)


def complete_company(identity, context, raw, *, diagnostics=None, verified_root=None, replace_node=False):
    """Complete omissions, or rebuild a rejected optional company proposal from adopted roots."""
    from finresearch.workflow.analysis.analysis_diagnostics import diagnostic_scope
    from finresearch.workflow.analysis.context_analysis import _strict_json, decode_node_answer
    with diagnostic_scope(diagnostics, 'JSON_SYNTAX'):
        data = _strict_json(raw)
    # Missing/malformed wire takes the ordinary hard validation path.
    if not isinstance(data, dict) or 'company_decision' not in data:
        return raw, None
    with diagnostic_scope(diagnostics, 'WIRE_SHAPE'):
        submitted = validate_company_wire(data['company_decision'])
    return _complete_roots(identity, context, raw, data, diagnostics=diagnostics,
                           verified_root=verified_root, replace_node=replace_node, submitted=submitted)


def program_company(prepared, context, raw, root, *, diagnostics=None):
    from finresearch.contracts.context_quality_v2 import EvidenceRegistry
    from finresearch.contracts.context_wire import WIRE

    focus = context['canonical_packet']['planning_leaf_workset']['node_scope']
    registry = EvidenceRegistry.model_validate(context['registry'])
    if (focus.get('company_rollup') != PROGRAM_ROOTS
            or not can_program_company(prepared.packet, focus, registry)):
        raise ValueError('Company synthesis requires the registered program handoff')
    decision = dict(wire_contract=WIRE, contract_revision='unified_quality_1',
        proposal=dict(reviewed_refs=[], mutations=[], relations=[], needs=[]),
        answer_item_evaluations=[], need_evaluations=[], evidence_uses=[], finding_boundaries=[])
    data = {**root['answer'], 'company_decision': decision}
    return _complete_roots(prepared.identity, context, raw, data, diagnostics=diagnostics,
                           verified_root=root, program=True)


def _complete_roots(identity, context, raw, data, *, diagnostics, verified_root,
                    replace_node=False, submitted=None, program=False):
    from finresearch.workflow.analysis.analysis_diagnostics import diagnostic_scope
    from finresearch.workflow.analysis.context_analysis import decode_node_answer

    decision = data['company_decision']
    packet = context['canonical_packet']
    workset = packet['planning_leaf_workset']
    focus = workset['node_scope']
    company = identity.company_id
    required = {i['item_id']: i for i in packet['spec']['answer_items'] if company in i['company_ids']}
    others = {v['item_id']: v for v in focus.get('other_item_roots', ())}
    current = focus['item_id']
    if verified_root is not None and not program:
        if (verified_root['summary']['status'] != 'LIMITED'
                or not (verified_root['summary']['evidence_refs'] or replace_node) or packet.get('research_needs')):
            return raw, None
        if replace_node:
            from finresearch.workflow.choices.context_wire import bind_references
            with diagnostic_scope(diagnostics, 'REFERENCE_BINDING'):
                bind_references(submitted, packet, context['projection'])
                years = set(packet['spec']['scope']['fiscal_years'])
                entries = [m.get('payload') for m in decision['proposal']['mutations']]
                entries.extend(decision['proposal']['needs'])
                if any(v and v.get('fiscal_year') is not None and v['fiscal_year'] not in years for v in entries):
                    raise ValueError('Company decision contains a year outside the frozen scope')
            data = {**verified_root['answer'], 'company_decision': decision}
        # No company-authored judgments, relations, review roles or proposed
        # sources survive this rewrite. The registered root remains unchanged.
        decision.update(proposal=dict(reviewed_refs=[], mutations=[], relations=[], needs=[]),
                        answer_item_evaluations=[], need_evaluations=[], evidence_uses=[], finding_boundaries=[])
    evaluations = decision['answer_item_evaluations']
    present = {row['item_id']: row for row in evaluations}
    if len(evaluations) != len(present) or not present.keys() <= required.keys():
        return raw, None
    missing = sorted(required.keys() - present.keys())
    empty = sorted(item for item, row in present.items()
                   if required[item]['mandatory'] and row['company_id'] == company
                   and not (row['finding_refs'] or row['finding_reviews'] or row['gap_refs']))
    if not (missing or empty):
        return raw, None
    with diagnostic_scope(diagnostics, 'DECISION_CONSISTENCY'):
        if set(others) | {current} != required.keys() or len(others) != len(focus.get('other_item_roots', ())):
            raise ValueError('Company completion requires every frozen item root')
    root = verified_root or decode_node_answer(identity, context, raw, diagnostics=diagnostics, node_only=True)
    roots = {k: v['summary'] for k, v in others.items()} | {current: root['summary']}
    with diagnostic_scope(diagnostics, 'DECISION_CONSISTENCY'):
        if any(roots[item]['status'] not in {'ANSWERED', 'LIMITED'} for item in missing):
            raise ValueError('Company completion requires a closed adopted root for each omitted item')
    projection = context['projection']
    allowed = projection['manifest']
    delivered = set(map(ref_key, allowed['record_refs']))
    records = {key: row['payload'] for key, row in records_by_ref(packet).items()}
    requirements = {v['item_id']: v for v in context['registry']['requirements'] if v['company_id'] == company}
    local_read = 'node_read' in workset
    lookup = _registry(context['registry'], packet=packet) if replace_node or local_read or program else None
    limitations = {}
    bindings = {}
    limited_facets = {}
    rebuilt_findings = set()
    local_anchors = {}
    share_anchors = local_read or program
    if share_anchors:
        for mutation in decision['proposal']['mutations']:
            payload = mutation.get('payload') or {}
            if (mutation['operation'] == 'CREATE' and payload.get('kind') == 'PHENOMENON'
                    and payload['company_id'] == company):
                key = stable_sha256([payload['anchor'], payload['fiscal_year'], payload['phenomenon_type']])
                local_anchors[key] = mutation['local_id']
    for item in sorted([*missing, *empty]):
        summary = roots[item]
        existing = present.get(item)
        if existing is not None and (existing['status'] != summary['status'] or not summary['evidence_refs']):
            continue
        req = requirements[item]
        findings = []
        boundaries = list(summary['limitations'])
        if not boundaries:
            boundaries.append('本问仅交接已核验根节点的原资料与适用范围。')
        # The root text may carry C4's explicit unverified-number warning.
        # Keep the source-backed findings and retain that warning separately.
        explanation = summary['conclusion']
        if explanation.startswith('待复核的分析表述：'):
            explanation = '本问的自由分析文字待核。可用结论限于已绑定的证据。'

        def finding(anchor, year, text, kind, attribution, facets=()):
            key = stable_sha256([anchor, year] if replace_node else [item, anchor])
            phenomenon_type = 'NUMERIC' if 'calculation_ref' in anchor else 'DISCLOSURE'
            anchor_key = stable_sha256([anchor, year, phenomenon_type]) if share_anchors else None
            existing_finding = local_anchors.get(anchor_key)
            local = existing_finding or 'root-finding-' + key[:24]
            ref = dict(record_id=local, version=1, kind='PHENOMENON')
            if existing_finding is None and key not in rebuilt_findings:
                rebuilt_findings.add(key)
                if share_anchors:
                    local_anchors[anchor_key] = local
                base_limits = ['只采用已核原始披露及其适用范围。'] if replace_node else boundaries
                decision['proposal']['mutations'].append(dict(operation='CREATE', local_id=local,
                    reason='按已经校验的问项根投影所用证据。', payload=dict(kind='PHENOMENON', company_id=company,
                    fiscal_year=year, phenomenon_type=phenomenon_type, relevance=text, limitations=base_limits, anchor=anchor)))
            findings.append(dict(finding_ref=ref, observation=text, contribution='DESCRIBE',
                                 effect='保留已核问项的原证据范围。', boundary=boundaries[0]))
            decision['finding_boundaries'].append(dict(company_id=company, item_id=item, finding_ref=ref,
                fact_kind=kind, attribution=attribution, unknowns=boundaries))
            if facets:
                decision['evidence_uses'].append(dict(company_id=company, item_id=item, finding_ref=ref,
                    facet_ids=facets, quote_ids=[], source_slice_ids=[anchor['source_slice_id']],
                    role='DESCRIBE', explanation=text))

        selected = set(map(ref_key, summary['evidence_refs']))
        # A covered supplemental excerpt may use another locator ID for the
        # same reviewed PDF cells. Match those cells for the owning item only.
        reviewed_ranges = replace_node or program or (local_read and item == current)
        catalog = projection['payload'].get('fact_catalog') if reviewed_ranges else None
        item_key = company + ':' + item
        facets_by_id = catalog['items'][item_key]['facets'] if catalog else None
        reviewed = reviewed_source_cells(packet, req, lookup,
            active_facets=projection['activated'].get(item_key, ())) if reviewed_ranges else None
        unadopted = {}
        for ref in summary['evidence_refs']:
            key = ref_key(ref)
            if key not in delivered:
                raise ValueError('Company completion root contains an undelivered reference')
            if ref['kind'] == 'CALCULATION':
                calc = records[key]['calculation']
                finding({'calculation_ref': ref}, calc['comparison_period'][-1], '本问采用已登记计算。',
                        'DETERMINISTIC_CALCULATION',
                        {'attributed_speaker': 'NOT_APPLICABLE', 'fact_type': 'REGISTERED_CALCULATION'})
        for handle, region in allowed['source_slice_ranges'].items():
            if (ref_key(region['source_ref']) not in selected
                    or not any(_within(old, region) for old in summary.get('source_ranges', ()))):
                continue
            if reviewed is not None and not _covered(_cells(_slice(packet, region)), reviewed):
                continue
            if facets_by_id is not None:
                # The frozen catalog links equivalent excerpts by source identity,
                # physical coordinates and exact text, not by a guessed page.
                facets = [ident for ident, facet in facets_by_id.items()
                          if facet['scope_kind'] != 'COUNTEREVIDENCE' and any(
                              'SOURCE_SLICE:' + handle in group['source_handles'] for group in facet['alternatives'])]
            else:
                facets = [f['facet_id'] for f in req['facets'] if f['scope_kind'] != 'COUNTEREVIDENCE'
                          and any(_within(region, src) for group in f['alternatives'] for src in group)]
            if not facets:
                continue
            source = projection['payload']['source_slices'][handle]
            finding({'source_slice_id': handle}, source['fiscal_year'], '本问保留该已采用披露范围。',
                    'DISCLOSURE', {'attributed_speaker': source['issuer'], 'fact_type': 'UNCLASSIFIED'}, facets)

        if summary['status'] == 'LIMITED' and findings:
            origins = summary.get('source_ranges', ())
            for facet in req['facets']:
                if not facet['alternatives'] or (facet['scope_kind'] != 'FACT' and not reviewed_ranges):
                    continue
                if reviewed_ranges:
                    covered = any(covers(packet, group, origins, registry=context['registry'])
                                  for group in facet['alternatives'])
                else:
                    covered = any(all(any(_within(used, source) for used in origins) for source in group)
                                  for group in facet['alternatives'])
                if covered:
                    continue
                ident = facet['facet_id']
                unadopted[ident] = f'本问的根证明未采用资料项（{ident}），相关结论仍待核实。'
        if existing is not None and not findings:
            continue
        qualifiers = [] if existing is None else list(existing['limitation_requirements'])
        reason = 'MISSING_EVIDENCE' if summary['status'] == 'LIMITED' and not findings else 'SOURCE_BOUNDARY'
        qualifiers.extend(dict(reason_code=reason, detail=text, refs=[]) for text in boundaries
                          if text not in {q['detail'] for q in qualifiers})
        qualifiers.extend(dict(reason_code='MISSING_EVIDENCE', detail=text, refs=[])
                          for text in unadopted.values()
                          if not any(q['detail'] == text and q['reason_code'] == 'MISSING_EVIDENCE'
                                     for q in qualifiers))
        values = dict(company_id=company, item_id=item, status=summary['status'],
            finding_refs=[v['finding_ref'] for v in findings], finding_reviews=findings,
            gap_refs=[], explanation=explanation, limitation_requirements=qualifiers)
        if existing is None:
            evaluations.append(values)
        else:
            existing.update(values)
        if unadopted:
            limited_facets[item] = unadopted
        limitations[item] = boundaries
        bindings[item] = {'node_id': summary['node_id'], 'summary_sha256': stable_sha256(summary),
                          'validation_sha256': others[item]['validation_sha256'] if item in others else None}
    filled = sorted(bindings.keys() & set(empty))
    if verified_root is not None and not decision['proposal']['mutations']:
        return raw, None
    if not (missing or filled):
        return raw, None
    trace = dict(kind=COMPLETION, missing_item_ids=missing, roots=bindings, limitations=limitations,
                 limited_facets=limited_facets, raw_response_sha256=hashlib.sha256(raw.encode('utf-8')).hexdigest())
    if filled:
        trace['empty_item_ids'] = filled
    if program:
        trace['production'] = PROGRAM_ROOTS
    elif verified_root is not None:
        trace['recovery'] = ('REJECTED_NODE_TEXT_REBUILT_FROM_ADOPTED_ROOTS'
                             if replace_node and verified_root['summary']['evidence_refs'] else
                             'UNSOURCED_NODE_LIMITED_FROM_ADOPTED_ROOTS' if replace_node else
                             'REJECTED_COMPANY_ADOPTION_REBUILT_FROM_ROOTS')
    return encoded(data), trace
