"""EXPLICIT SYNTHETIC ENGINEERING FIXTURES. No AI quality certification.

Extracted from existing C4/C6/C7 offline acceptance helpers for the new demo;
never imported by the production pipeline or used as a natural research answer.
"""
import copy
import hashlib
import json
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.analysis.context_analysis import WIRE
QUERY = '股份支付'

def engineering_wire(context, *, answered=False, wire_contract=None):
    """Declared replay fixture only; never used by production or as model output."""
    packet, projection = context['canonical_packet'], context['projection']
    requirements = context['registry']['requirements']
    calculations = {r['payload']['slot']: r for r in packet['records']
                    if r['lifecycle'] == 'CURRENT' and r['payload']['kind'] == 'CALCULATION'}
    units = {q['quote_id']: q for q in packet['quote_units']}
    mutations, evaluations, uses, boundaries, anchors = [], [], [], [], {}
    def finding(kind, identifier):
        key = kind + ':' + identifier
        if key in anchors:
            return anchors[key]
        ref = {'record_id': 'fixture-' + hashlib.sha256(key.encode()).hexdigest()[:16],
               'version': 1, 'kind': 'PHENOMENON'}
        anchor = {kind: identifier}
        year = 2024
        if kind == 'calculation_ref':
            anchor = {kind: calculations[identifier]['ref']}
            year = calculations[identifier]['payload']['calculation']['comparison_period'][-1]
        mutations.append({'operation': 'CREATE', 'local_id': ref['record_id'],
            'reason': '显式机械采用验收fixture，不代表AI内容质量', 'payload': {
                'kind': 'PHENOMENON', 'company_id': packet['company_id'], 'fiscal_year': year,
                'phenomenon_type': 'NUMERIC' if kind == 'calculation_ref' else 'DISCLOSURE',
                'relevance': '复原已登记事实以验收真实采用范围', 'limitations': ['工程回放未经独立内容认证'],
                'anchor': anchor}})
        anchors[key] = ref
        return ref
    for requirement in requirements:
        key = requirement['company_id'] + ':' + requirement['item_id']
        choice = projection['payload']['selection'][key]
        finds = []
        chosen = [('quote_id', q) for q in choice['quote_ids']]
        chosen += [('source_slice_id', s) for s in choice['source_slice_ids']]
        chosen += [('calculation_ref', s) for s in requirement['required_calculation_slots'] if s in calculations]
        for kind, identifier in chosen:
            ref = finding(kind, identifier)
            finds.append(ref)
            if kind != 'calculation_ref':
                # Attach only facets to which this exact source contributes.
                from finresearch.workflow.evidence.context_evidence import _required, _registry, _cells, _slice, quote_ranges
                cells = {}
                if kind == 'quote_id':
                    for region in quote_ranges(packet, units[identifier]):
                        cells.update(_cells(_slice(packet, region)))
                else:
                    cells.update(_cells(_slice(packet, projection['payload']['source_slices'][identifier]['origin'])))
                prepared = projection['payload'].get('activation', {}).get('prepared_facets', projection['activated'])
                facets = [f['facet_id'] for f in requirement['facets'] if (f['mandatory'] or f['facet_id'] in
                    prepared.get(key, ())) and any(any(cells.get(p) == char for p, char in
                    _required(packet, group, _registry(context['registry'])).items()) for group in f['alternatives'])]
                uses.append({'company_id': requirement['company_id'], 'item_id': requirement['item_id'],
                    'finding_ref': ref, 'facet_ids': facets, 'quote_ids': [identifier] if kind == 'quote_id' else [],
                    'source_slice_ids': [identifier] if kind == 'source_slice_id' else [],
                    'role': 'CONTEXT', 'explanation': '显式选择实际原文，不以来源页存在替代采用'})
            issuer = (projection['payload']['source_slices'][identifier]['issuer'] if kind == 'source_slice_id'
                      else units[identifier]['issuer'] if kind == 'quote_id' else None)
            boundaries.append({'company_id': requirement['company_id'], 'item_id': requirement['item_id'],
                'finding_ref': ref, 'unknowns': ['尚未独立验证经营机制及内容充分性'],
                'fact_kind': 'DETERMINISTIC_CALCULATION' if kind == 'calculation_ref' else
                             'AUDIT_PROCEDURE' if issuer == 'AUDITOR' else 'DISCLOSURE'})
        evaluations.append({'company_id': requirement['company_id'], 'item_id': requirement['item_id'],
            'status': 'ANSWERED' if answered else 'LIMITED', 'finding_refs': finds,
            'finding_reviews': [{'finding_ref': r, 'observation': '实际选择锁定原文或登记计算进行工程核对',
                'contribution': 'CONTEXT', 'effect': '只验收范围及成果的机械绑定',
                'boundary': '不认证经营机制和独立内容质量'} for r in finds],
            'explanation': '合成离线工程回放，不代表真实AI研究答案',
            'limitation_requirements': [] if answered else [{'reason_code': 'MISSING_EVIDENCE',
                'detail': '本回放未完成独立内容及经营机制审阅'}]})
    for row in packet['records']:
        if row['payload']['kind'] in {'PHENOMENON', 'JUDGMENT', 'GAP'}:
            mutations.append({'operation': 'KEEP', 'target': row['ref'], 'reason': '仅供工程复核fixture'})
    # Explicit fixture emission for the selected contract, never production
    # response repair or a rewrite of an original model reply.
    selected_wire = (projection['requested_schema']['properties']['wire_contract']['const']
                     if wire_contract is None else wire_contract)
    if selected_wire == 'CONTEXT_ANALYSIS_SELECTION_2':
        for boundary in boundaries:
            numeric = boundary['fact_kind'] == 'DETERMINISTIC_CALCULATION'
            boundary['attribution'] = {'attributed_speaker': 'NOT_APPLICABLE' if numeric else 'UNKNOWN',
                'fact_type': 'REGISTERED_CALCULATION' if numeric else 'DISCLOSURE'}
            if not numeric:
                boundary['fact_kind'] = 'DISCLOSURE'
        for evaluation in evaluations:
            evaluation['gap_refs'] = []
            for qualifier in evaluation['limitation_requirements']:
                qualifier['refs'] = []
    elif selected_wire != WIRE:
        raise ValueError('Unknown engineering fixture wire')
    workset = projection["payload"].get("planning_leaf_workset")
    if workset:
        by_item = {row["item_id"]: row for row in evaluations}
        selected_calculations = [record["ref"] for slot, record in calculations.items()
                                 if "calculation_ref:" + slot in anchors]
        for tree in workset["trees"]:
            evaluation = by_item[tree["answer_item_id"]]
            evaluation["leaf_answers"] = []
            for node in tree["nodes"]:
                if node["kind"] != "LEAF" or node["id"] in workset.get("retained_answers", {}):
                    continue
                evidence = workset["leaf_evidence"][node["id"]]
                selected = [row["evidence_id"] for row in evidence if row["state"] == "DELIVERED" and (
                    row["kind"] in {"METRIC", "REPORTED_AMOUNT"} or row["kind"] == "CALCULATION" and
                    any(ref in selected_calculations for ref in row["refs"]))]
                evaluation["leaf_answers"].append(dict(leaf_id=node["id"], status=evaluation["status"],
                    conclusion="当前证据仅支持已登记并引用的事实。", evidence_ids=selected,
                    limitation="本回复只验证材料交付和采用。"))
    return {'wire_contract': selected_wire, 'contract_revision': 'unified_quality_1',
        'proposal': {'reviewed_refs': [r['ref'] for r in packet['records']], 'mutations': mutations,
                     'relations': [], 'needs': []},
        'answer_item_evaluations': evaluations, 'need_evaluations': [],
        'evidence_uses': uses, 'finding_boundaries': boundaries}

def synthetic_wire(prepared):
    """TEST FIXTURE ONLY. Program-written prose must never serve as AI output.

    This explicit trivial synthetic response exercises bindings, not readability
    or financial meaning. Real-model and independent review remain C8 work.
    """
    h = prepared.context_artifact['handoff']
    paragraphs = []
    labels = {'revenue_growth': '营业收入增长率', 'operating_cash_flow_net_growth': '经营现金流净额增长率',
        'revenue': '营业收入', 'operating_cash_flow_net': '经营活动现金流量净额',
        'accounts_receivable': '应收账款账面价值',
        'ocf_revenue_ratio_2023': '经营现金流净额与收入比率',
        'ocf_revenue_ratio_2024': '经营现金流净额与收入比率',
        'revenue_ocf_growth_gap_pp': '营业收入增长率减经营现金流增长率'}
    for handle, c in h['catalog']['statements'].items():
        text = ''
        for slot in c['number_slots']:
            years = '—'.join(str(y) for y in dict.fromkeys(slot['period']))
            text += (c['company_id'] + ' ' + years + '年' + (slot.get('label') or labels[slot['metric_or_slot']]) + '为'
                + '{{number:' + slot['number_slot_id'] + ':2}}。')
        if not text:
            text = '本项仅描述已登记披露内容，不新增经营原因。'
        text += '{{claim:' + handle + '}}'
        for b in c['required_boundary_handles']:
            group = h['catalog']['boundaries'][b]
            text += '；'.join(q['requirement']['detail'] for q in group['original_requirements']) + '。{{boundary:' + b + '}}'
        paragraphs.append({'paragraph_id': 'synthetic-' + handle, 'text': text})
    reached = {b for c in h['catalog']['statements'].values() for b in c['required_boundary_handles']}
    for handle, b in h['catalog']['boundaries'].items():
        if handle not in reached:
            paragraphs.append({'paragraph_id': 'synthetic-' + handle,
                'text': '；'.join(q['requirement']['detail'] for q in b['original_requirements']) + '。{{boundary:' + handle + '}}'})
    return {'wire_contract': 'QUALITY_WRITER_SELECTION_3', 'final_revision': prepared.packet.final_revision,
        'final_packet_sha256': prepared.identity.packet_sha256, 'paragraphs': paragraphs}

def first_wire(prepared, *, supplement=True):
    wire = engineering_wire(prepared.context)
    calc = next(r for r in prepared.context['canonical_packet']['records']
        if r['payload']['kind'] == 'CALCULATION' and r['payload']['slot'] == 'revenue_growth')
    phenomenon = next(m for m in wire['proposal']['mutations']
        if m.get('payload', {}).get('anchor', {}).get('calculation_ref') == calc['ref'])
    pref = {'record_id': phenomenon['local_id'], 'version': 1, 'kind': 'PHENOMENON'}
    for n in range(2):
        ref = {'record_id': f'old-j{n}', 'version': 1, 'kind': 'JUDGMENT'}
        wire['proposal']['mutations'].append({'operation': 'CREATE', 'local_id': ref['record_id'],
            'reason': '工程反证复核样例；未认证经营机制', 'payload': {
                'kind': 'JUDGMENT', 'company_id': prepared.packet.company_id, 'fiscal_year': 2024,
                'statement': '收入规模增加仍不能证明现金质量' + ('改善' if n else '稳定'),
                'basis_summary': '仅登记计算，和之后新原文没有旧依赖边', 'status': 'QUALIFIED_SUPPORTED',
                'assertion_ceiling': '仅数值背景，不认证经营机制', 'limitations': ['合成工程回放'],
                'phenomenon_refs': [pref], 'dependencies': [pref, calc['ref']],
                'answer_item_ids': ['i0'], 'claim_class': 'DESCRIPTIVE_RELATION'}})
        wire['proposal']['relations'].append({'judgment_ref': ref, 'source_ref': calc['ref'],
            'relation': 'SUPPORT', 'explanation': '仅核验图关系和复核，不认证内容充分性',
            'assertion_ceiling': '仅登记计算背景', 'evaluation_source': 'MODEL_SELF'})
    if supplement:
        gap = {'record_id': 'new-gap', 'version': 1, 'kind': 'GAP'}
        wire['proposal']['mutations'].append({'operation': 'CREATE', 'local_id': gap['record_id'],
            'reason': '显式工程补查需求', 'payload': {'kind': 'GAP', 'company_id': prepared.packet.company_id,
                'fiscal_year': 2024, 'question': '补查新原文后复核旧卡片', 'importance_reason': '工程覆盖增量路径',
                'completion_condition': '实际读取新来源并逐卡片复核', 'status': 'OPEN',
                'answer_requirement_ids': ['r1']}})
        wire['proposal']['needs'] = [{'local_id': 'new-need', 'company_id': prepared.packet.company_id,
            'kind': 'TEXT_EVIDENCE', 'fiscal_year': 2024, 'query': QUERY,
            'purpose': '机械反证处理回放，不是实质反证认定', 'target_refs': [gap],
            'answer_requirement_ids': ['r1'], 'answer_item_ids': ['i0'],
            'completion_condition': '取得原文并逐卡复核，不能把读取认定为事实已证实', 'priority_reason': '开发回放',
            'origin': 'ANALYSIS_GAP'}]
        wire['answer_item_evaluations'][0].update(status='OPEN', gap_refs=[gap])
    return wire

def recheck_wire(prepared, *, disposition='WEAKENED', previous=None):
    wire = engineering_wire(prepared.context)
    packet = prepared.context['canonical_packet']
    new = next(r for r in packet['records'] if r['payload']['kind'] == 'EVIDENCE'
        and r['ref'] in packet['delta']['new_refs'])
    for mutation in wire['proposal']['mutations']:
        if mutation['operation'] != 'KEEP':
            continue
        old = next(r for r in packet['records'] if r['ref'] == mutation['target'])
        if old['payload']['kind'] == 'JUDGMENT':
            if disposition == 'WITHDRAW':
                mutation.update(operation='WITHDRAW')
            elif disposition != 'KEEP':
                payload = copy.deepcopy(old['payload'])
                payload.update(status=disposition, dependencies=[*payload['dependencies'], new['ref']],
                    basis_summary='新原文到达后的显式工程复核，未认证语义')
                mutation.update(operation='REVISE', payload=payload)
                wire['proposal']['relations'].append({'judgment_ref': old['ref'] | {'version': old['ref']['version'] + 1},
                    'source_ref': new['ref'], 'locator_indexes': [0], 'relation': 'WEAKEN',
                    'explanation': '合成反向关系用于验证旧边以外的公司级复核',
                    'assertion_ceiling': '不作为实际股份支付影响或因果认证', 'evaluation_source': 'MODEL_SELF'})
        elif old['payload']['kind'] == 'GAP':
            mutation.update(operation='REVISE', payload=old['payload'] | {'status': 'LIMITED',
                'resolution_refs': [new['ref']], 'resolution_evaluation': '已读取；工程回放未执行独立内容审阅'})
    wire['need_evaluations'] = [{'need_id': n['local_id'], 'status': 'LIMITED', 'basis_refs': [new['ref']],
        'finding_refs': [], 'not_used_reason': '工程补查仅验证复核链，不将新原文冒称经营结论',
        'explanation': '材料已读但不认证完成实质研究', 'effect_summary': '仅补充待复核原文，不认证经营影响',
        'limitations': ['独立内容未验收']}
        for n in packet['research_needs']]
    if previous is not None:
        replacements, reused = {}, set()
        for mutation in wire['proposal']['mutations']:
            if mutation['operation'] == 'CREATE' and mutation['local_id'] in previous['result']['assigned_refs']:
                name = mutation['local_id']; target = previous['result']['assigned_refs'][name]
                replacements[name] = target
                reused.add(name)
        wire['proposal']['mutations'] = [m for m in wire['proposal']['mutations']
            if not (m['operation'] == 'CREATE' and m['local_id'] in reused)]
        def rewrite(value):
            if isinstance(value, dict):
                if set(value) == {'record_id', 'version', 'kind'}:
                    return replacements.get(value['record_id'], value)
                return {k: rewrite(v) for k, v in value.items()}
            if isinstance(value, list): return [rewrite(v) for v in value]
            return value
        wire = rewrite(wire)
    return wire

