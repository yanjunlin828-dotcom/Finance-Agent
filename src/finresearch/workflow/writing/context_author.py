"""C5: accepted C4 facts -> immutable units and minimal, non-executable input.

No transport, new research, q1 upgrade, guessed comparison, or generated prose.
The archive retains all checking material; only selected facts reach messages.
"""
import copy
from dataclasses import dataclass
import hashlib
import json

from finresearch.contracts.context_author import (
    WritingUnit, ReviewedWritingUnit, NumberObligation, AuthorObligations,
    ReviewedAuthorObligations, AuthorHandoff, AuthorProjectionIdentity)
from finresearch.contracts.context_analysis import AcceptedContextAnalysisEnvelope
from finresearch.contracts.metrics import CALCULATION_FORMATS, stable_sha256
from finresearch.workflow.evidence.context_requirements import slot_shape
from finresearch.storage.research_store_v2 import encoded, remap, CommitConflict
from finresearch.storage.session_store import task_lock, UnsafeResume
from finresearch.workflow.projection.analysis_packets import measure_messages
from finresearch.workflow.evidence.context_evidence import ref_key, quote_ranges, _slice
from finresearch.workflow.projection.context_projection import _directory
from finresearch.workflow.analysis.context_analysis import verify_context_commit
from finresearch.workflow.projection.quality_projection import answer_projection
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.analysis.context_fulfillment import accepted_closure as _closure, number_slot_id, assess_fulfillment

NUMBER_POLICY = 'context-author-numbers-1'
RULES = {'version': 'context-author-1', 'execution': 'CLOSED_UNTIL_C6',
         'numbers': 'INDEPENDENT_PROTOCOL_AND_ITEM_OBLIGATIONS',
         'quotes': 'ACTUAL_ADOPTED_ONLY', 'text': 'EXACT_PHYSICAL_UNION',
         'semantic_certification': False}
PROMPT = """首段用读者的话直接回答原问题；若只能部分作答，把能判断什么、哪一问仍待核实一起说清。
接下来围绕这个答案组织已采用的子结论：哪项证据支持或削弱哪一层判断，它会怎样影响对原问题的理解。
解释比率时交代分子、分母和期间，并结合已采用的口径说明变化意味着什么、还缺什么。资料范围放在它影响的判断旁。
exact_source绑定精确原文目录；REGISTERED_SOURCE_SLICE不是旧COMPLETE引文。仅使用已接受的命题及其适用范围。
"""


def _number(record, *, observations=False):
    p = record['payload']
    if observations and p['kind'] == 'OBSERVATION':
        from decimal import Decimal
        o = p['observation']
        if (o['value_status'] != 'OBSERVED' or o['standard_value'] is None
                or not Decimal(str(o['standard_value'])).is_finite()
                or o['standard_unit'] != 'CNY_YUAN' or o['currency'] != 'CNY'
                or o['statement_scope'] != 'CONSOLIDATED'
                or o['review_status'] not in {'HUMAN_VERIFIED', 'SOURCE_CHECKED'}):
            return None
        return {'number_slot_id': number_slot_id(record['ref']),
            'record_ref': record['ref'], 'company_id': o['company_id'],
            'fiscal_year': o['fiscal_year'], 'period': [o['fiscal_year']],
            'metric_or_slot': o['metric_id'], 'output_unit': o['standard_unit'],
            'value': o['standard_value'], 'allowed_format': 'AMOUNT_CNY'}
    if p['kind'] == 'CALCULATION' and p['calculation']['status'] == 'VALID':
        c = p['calculation']
        return {'number_slot_id': number_slot_id(record['ref']),
            'record_ref': record['ref'], 'company_id': c['company_id'],
            'fiscal_year': c['comparison_period'][-1], 'period': c['comparison_period'],
            'metric_or_slot': p['slot'], 'output_unit': c['output_unit'], 'value': c['value'],
            'allowed_format': CALCULATION_FORMATS[c['output_unit']]}
    return None


def _claim_numbers(record, dependencies, packet, *, reviewed, cache):
    """Expose existing numbers only inside this accepted claim's period domain."""
    p = record['payload']
    years = {p['fiscal_year']}
    if p['kind'] == 'JUDGMENT':
        # The accepted judgment is the comparison authority; the author may
        # not synthesize it by combining unrelated one-year claim handles.
        for r in dependencies.values():
            payload = r['payload']
            if payload['kind'] == 'CALCULATION':
                years.update(payload['calculation']['comparison_period'])
            elif payload['kind'] == 'OBSERVATION':
                years.add(payload['observation']['fiscal_year'])
    elif p.get('phenomenon_type') == 'NUMERIC':
        for ref in p['dependencies']:
            direct = dependencies[ref_key(ref)]['payload']
            if direct['kind'] == 'CALCULATION':
                years.update(direct['calculation']['comparison_period'])
    result = []
    for _, r in sorted(dependencies.items()):
        number = _number(r, observations=reviewed)
        if number is None:
            continue
        if reviewed:
            if number['company_id'] != p['company_id'] or not set(number['period']) <= years:
                raise ValueError('C5数字超出已接受命题的公司/期间')
            from finresearch.workflow.analysis.context_attribution import numeric_source_attribution
            key = ref_key(r['ref'])
            if key not in cache:
                cache[key] = numeric_source_attribution(packet, r).model_dump(mode='json')
            number['attribution'] = cache[key]
        result.append(number)
    return result, sorted(years)


def _slot_shape(protocol, slot):
    """Derive period/unit from frozen registered formulas, not available records."""
    period, unit = slot_shape(protocol, slot)
    return list(period), unit


def qualifier_applies(q, claim, reached, writing_policy):
    """Item-owned limits are local; source-owned limits follow real ancestry."""
    return ((not q['company_ids'] or claim['company_id'] in q['company_ids']) and
        (writing_policy is None or not q['item_ids'] or claim['item_id'] in q['item_ids']) and
        (any(ref_key(r) in reached for r in q['applies_to_refs']) or
         not q['applies_to_refs'] and (not q['item_ids'] or claim['item_id'] in q['item_ids'])))


def shared_boundary(q, writing_policy):
    if writing_policy is None:
        return not q.get('local_only', False) and not q['item_ids'] and not q['applies_to_refs']
    return (not q.get('local_only', False) and not q['item_ids'] and
        q['requirement']['reason_code'] in {'SOURCE_BOUNDARY', 'COMPANY_ATTRIBUTION', 'AUDITOR_SCOPE', 'PARTIAL_QUOTE'})


def build_handoff(spec, current, relations, commits, contexts, protocol, protocol_text, stop, source_lock_sha256):
    """Pure deterministic projection. Runtime entry below first replays receipts.

    Missing obligations produce a reviewable failed preflight, never a smaller
    obligation list. Invalid identities/closures fail closed before projection.
    """
    from finresearch.workflow.candidates.context_repair_ingress import semantic_context
    contexts = {company: semantic_context(context) for company, context in contexts.items()}
    from finresearch.workflow.projection.quality_projection import WRITING_POLICY
    policies = {c['accepted_analysis']['context_acceptance'].get('writing_policy') for c in commits.values()}
    if len(policies) != 1 or not policies <= {None, WRITING_POLICY}:
        raise ValueError('C5不能混合不同冻结成文规则')
    writing_policy = next(iter(policies))
    if any((context.get('analysis_ingress') or {}).get('writing_policy') != writing_policy
           for context in contexts.values()):
        raise ValueError('C5成文规则不等于原分析输入')
    current = copy.deepcopy(current)
    if (hashlib.sha256(protocol_text.encode('utf-8')).hexdigest() != spec.protocol_sha256
            or json.loads(protocol_text) != protocol):
        raise ValueError('C5协议不是任务冻结版本')
    records = {ref_key(r['ref']): r for r in current if r['lifecycle'] == 'CURRENT'}
    if len(records) != sum(r['lifecycle'] == 'CURRENT' for r in current):
        raise ValueError('C5当前记录身份重复')
    errors, units, claims, source_specs, qualifiers, used_records = [], [], {}, {}, {}, {}
    requirements, parent_items, accepted_payloads = {}, {}, {}
    single_observation_slots = set()
    from finresearch.workflow.evidence.context_requirements import bound_analysis_requirements
    from finresearch.workflow.orchestration.unified_inputs import REVIEWED_CONTEXT_PROFILE
    reviewed = protocol.get('context_profile') == REVIEWED_CONTEXT_PROFILE
    bindings, numeric_attributions, numeric_sources = {}, {}, {}
    spec_raw = spec.model_dump(mode='json')
    unavailable = stop.get('stop_detail', {}).get('unavailable_items', ())
    absent = {entry['company_id'] for entry in unavailable}
    if absent and (not reviewed or stop['status'] != 'LIMITED_READY_FOR_WRITER'
                   or not commits or absent.intersection(commits)):
        raise ValueError('缺资料的公司只能随已有正式分析的有限报告交接')
    for company in spec.scope.companies:
        if company in absent or not any(company in i.company_ids for i in spec.answer_items):
            continue
        commit, context = commits[company], contexts[company]
        if context['canonical_packet']['spec'] != spec_raw:
            raise ValueError('C5冻结任务与接受来源不一致')
        binding = bound_analysis_requirements(context['canonical_packet'], context)
        if reviewed != (binding is not None):
            raise ValueError('C5不能混合旧协议与经审阅的要求绑定')
        if binding is not None:
            if binding.source_lock_sha256 != source_lock_sha256:
                raise ValueError('C5要求绑定的来源锁不符')
            bindings[company] = binding
            if len({b.run_sha256 for b in bindings.values()}) != 1:
                raise ValueError('C5不同公司未绑定同一冻结要求汇总')
        original = commit['accepted_analysis']['context_acceptance']
        from finresearch.workflow.evidence.context_adoption import validate_adoption, candidate_view
        expected = {}
        for (rid, version, kind), payload in candidate_view(context['canonical_packet'],
                commit['accepted_analysis']['response']).items():
            ref = remap({'record_id': rid, 'version': version, 'kind': kind}, commit['result']['assigned_refs'])
            expected[ref_key(ref)] = remap(payload, commit['result']['assigned_refs'])
        accepted_payloads.update(expected)
        checked = validate_adoption(context['canonical_packet'], context['projection'],
            context['registry']['requirements'], commit['accepted_analysis']['response'],
            original['evidence_uses'], registry=context['registry'],
            finding_boundaries=original['finding_boundaries'])
        if checked != original['adoption_report'] or not checked['accepted']:
            raise ValueError('C5采用内容与C4证明复算不符')
        amounts, amount_roots, amount_proof_sha = (), {}, None
        if reviewed:
            from finresearch.workflow.writing.context_author_amounts import accepted_amounts
            amounts, amount_roots, amount_proof_sha = accepted_amounts(context, commit, binding.amount_plan)
        proof = remap(commit['accepted_analysis']['context_acceptance'], commit['result']['assigned_refs'])
        if (not proof['adoption_report']['accepted'] or proof['adoption_report_sha256'] !=
                stable_sha256(proof['adoption_report'])):
            raise ValueError('C5采用证明缺失或损坏')
        reqs = {(r['company_id'], r['item_id']): r for r in context['registry']['requirements']}
        requirements.update(reqs)
        for q in commit['qualifiers']:
            if q['qualifier_id'] in qualifiers and qualifiers[q['qualifier_id']] != q:
                raise ValueError('C5限定身份冲突')
            qualifiers[q['qualifier_id']] = q
        from finresearch.contracts.quality_v1 import RecordVersionQuality
        rows = answer_projection(spec, commit, tuple(RecordVersionQuality.model_validate(r) for r in current))
        for item in spec.answer_items:
            if company not in item.company_ids:
                continue
            row = next(r for r in rows if r['company_id'] == company and r['item_id'] == item.item_id)
            if row['status'] in {'PENDING_RECHECK', 'UNEVALUATED'}:
                raise ValueError('C5作者不能消费PENDING_RECHECK/UNEVALUATED问项')
            e = row['model_evaluation']; key = (company, item.item_id); req = reqs[key]
            if not req['confirmed']:
                errors.append(f'{company}:{item.item_id}:UNCONFIRMED_REQUIREMENT')
            reached = _closure(e['finding_refs'], records, relations)
            if any(expected.get(k) != r['payload'] for k, r in reached.items()):
                raise ValueError('C5当前成果内容不等于原接受闭包')
            # basis-only candidates do not become selectable author claims.
            used_records.update(reached)
            judgment_deps = set()
            for ref in e['finding_refs']:
                if ref['kind'] == 'JUDGMENT':
                    judgment_deps.update(_closure((ref,), records, relations))
            selected = [ref for ref in e['finding_refs'] if ref['kind'] == 'JUDGMENT'
                        or ref_key(ref) not in judgment_deps]
            local_claims = []
            direct_rows = {ref_key(b['finding_ref']): b for b in proof['finding_boundaries']
                           if b['fact_kind'] == 'VERIFIED_OBSERVATION' and (b['company_id'], b['item_id']) == key}
            for ref in selected:
                record = records[ref_key(ref)]; p = record['payload']
                if p.get('company_id') != company:
                    raise ValueError('C5命题串公司')
                dependencies = _closure((ref,), records, relations)
                numbers, years = _claim_numbers(record, dependencies, context['canonical_packet'],
                    reviewed=reviewed, cache=numeric_attributions)
                number_sources = set()
                if reviewed:
                    from finresearch.workflow.analysis.context_attribution import numeric_source_slices
                    for number in numbers:
                        number_key = ref_key(number['record_ref'])
                        if number_key not in numeric_sources:
                            numeric_sources[number_key] = numeric_source_slices(context['canonical_packet'], dependencies[number_key])
                            if writing_policy is not None:
                                from finresearch.workflow.evidence.context_evidence import _cells, _union
                                from finresearch.workflow.evidence.context_derived_amounts import _clipped_ranges
                                from finresearch.contracts.context_quality_v2 import SourceSlice
                                required = _union(_cells(SourceSlice.model_validate(s)) for s in context['registry']['slices'])
                                clipped = []
                                for source in numeric_sources[number_key]:
                                    regions = _clipped_ranges(source, required)
                                    clipped.extend(_slice(context['canonical_packet'], region) for region in regions)
                                    if not regions:
                                        clipped.append(source)
                                numeric_sources[number_key] = tuple(clipped)
                        identifiers = []
                        sources = numeric_sources[number_key]
                        if direct := direct_rows.get(ref_key(ref)):
                            if (number['record_ref'] != direct['observation_ref']
                                    or number['attribution'] != direct['number_source']):
                                raise ValueError('C5单值数字槽与C4原表观察证明不符')
                            if direct.get('row_range'):
                                sources = (_slice(context['canonical_packet'], direct['row_range']),)
                            elif not dependencies[ref_key(direct['statement_ref'])]['payload'].get('statement'):
                                raise ValueError('C5单值金额缺少已核报表字段')
                            single_observation_slots.add(number['number_slot_id'])
                        for source in sources:
                            identifier = 'numeric-source-' + stable_sha256(source.model_dump(mode='json', exclude={'text'}))[:32]
                            source_specs[identifier] = {'kind': 'REGISTERED_NUMERIC_SOURCE', 'issuer': source.issuer,
                                'sources': [source.model_dump(mode='json')]}
                            identifiers.append(identifier)
                        number['source_ids'] = sorted(identifiers)
                        number_sources.update(identifiers)
                    from finresearch.workflow.writing.context_author_amounts import select_amounts
                    derived, derived_sources = select_amounts(amounts, amount_roots, amount_proof_sha,
                        company, item.item_id, dependencies, context, source_specs, item_sources=reached)
                    numbers.extend(derived)
                    number_sources.update(derived_sources)
                    years = sorted(set(years) | {n['fiscal_year'] for n in derived})
                handle = 'c' + str(len(claims) + 1).zfill(4); local_claims.append(handle)
                claims[handle] = {'claim_ref': ref, 'company_id': company, 'item_id': item.item_id,
                    'statement': p['statement'],
                    'basis_refs': [r['ref'] for _, r in sorted(dependencies.items())
                                   if r['ref']['kind'] in {'EVIDENCE', 'OBSERVATION', 'CALCULATION'}],
                    'number_slots': numbers,
                    **({'period_scope': years, 'number_policy': NUMBER_POLICY} if reviewed else {}),
                    'evidence_ids': sorted(number_sources), 'qualifier_ids': []}
            uses = [u for u in proof['evidence_uses'] if (u['company_id'], u['item_id']) == key]
            bounds = [b for b in proof['finding_boundaries'] if (b['company_id'], b['item_id']) == key]
            if {ref_key(b['finding_ref']) for b in bounds} != {ref_key(r) for r in e['finding_refs']}:
                raise ValueError('C5成果边界不完整')
            if any(b['known_facts'] != [records[ref_key(b['finding_ref'])]['payload']['statement']]
                   or b['assertion_ceiling'] != req['assertion_ceiling'] for b in bounds):
                raise ValueError('C5已知事实或表述上限与接受成果不符')
            evidence = {i for handle in local_claims for i in claims[handle]['evidence_ids']}
            for use in uses:
                if use['finding_ref'] not in e['finding_refs']:
                    raise ValueError('C5采用对象不属于问项成果')
                for kind, ids in (('QUOTE', use['quote_ids']), ('REGISTERED_SOURCE_SLICE', use['source_slice_ids'])):
                    for identifier in ids:
                        if kind == 'QUOTE':
                            q = next(q for q in context['canonical_packet']['quote_units'] if q['quote_id'] == identifier)
                            if identifier not in context['projection']['manifest']['anchor_quote_ids']:
                                raise ValueError('C5未完整交付的引文')
                            regions = quote_ranges(context['canonical_packet'], q)
                            issuer = q['issuer']
                        else:
                            entry = context['projection']['payload']['source_slices'][identifier]
                            regions = [entry['origin']]; issuer = entry['issuer']
                        sources = [_slice(context['canonical_packet'], region) for region in regions]
                        if any(ref_key(s.origin.source_ref) not in reached for s in sources):
                            raise ValueError('C5采用来源不在成果闭包')
                        value = {'kind': kind, 'issuer': issuer,
                                 'sources': [s.model_dump(mode='json') for s in sources]}
                        if identifier in source_specs and source_specs[identifier] != value:
                            raise ValueError('C5同证据身份内容冲突')
                        source_specs[identifier] = value; evidence.add(identifier)
                        for handle in local_claims:
                            if ref_key(use['finding_ref']) in _closure((claims[handle]['claim_ref'],), records, relations):
                                claims[handle]['evidence_ids'].append(identifier)
            for boundary in bounds:
                if 'attribution' in boundary:
                    for handle in local_claims:
                        if claims[handle]['claim_ref'] == boundary['finding_ref']:
                            claims[handle]['attribution'] = copy.deepcopy(boundary['attribution'])
                q = {'requirement': {'reason_code': 'SOURCE_BOUNDARY',
                    'detail': '；'.join([boundary['assertion_ceiling'], *boundary['unknowns']])},
                    'applies_to_refs': [boundary['finding_ref']], 'item_ids': [item.item_id],
                    'company_ids': [company], 'mandatory': True, 'local_only': True}
                identifier = 'qual-' + stable_sha256(q)[:32]
                qualifiers[identifier] = {'qualifier_id': identifier, **q}
            if row['status'] != 'ANSWERED' and not (e['explanation'] and e['limitation_requirements']):
                errors.append(f'{company}:{item.item_id}:LIMITED_WITHOUT_EXPLICIT_BOUNDARY')
            check = next(c for c in proof['adoption_report']['item_checks']
                         if (c['company_id'], c['item_id']) == key)
            if row['status'] == 'ANSWERED' and (not local_claims or not check['structural_coverage']):
                errors.append(f'{company}:{item.item_id}:ANSWERED_WITHOUT_ADOPTED_CLOSURE')
            from finresearch.workflow.evidence.context_activation import accepted_item_policy
            activation = accepted_item_policy(context['projection'], proof['adoption_report'], company, item.item_id)
            def facet_view(f):
                value = {k: v for k, v in f.items() if k != 'alternatives'} | {
                    'active': f['mandatory'] or f['facet_id'] in context['projection']['activated'].get(company + ':' + item.item_id, []),
                    'adopted_status': check['adopted_facet_status'].get(f['facet_id'], 'NOT_ACTIVE'),
                    'evidence_ids': sorted({i for use in uses if f['facet_id'] in use['facet_ids']
                        for i in (*use['quote_ids'], *use['source_slice_ids'])})}
                if activation is not None:
                    value.update(active=f['facet_id'] in activation['active'],
                        activation_state=activation['states'][f['facet_id']],
                        required_for_full_answer=f['facet_id'] in activation['required'])
                return value
            unit_type = ReviewedWritingUnit if reviewed else WritingUnit
            units.append(unit_type(company_id=company, item_id=item.item_id,
                parent_requirement_id=item.parent_requirement_id, question=item.question,
                status=row['status'], accepted_commit_id=commit['result']['operation_id'],
                finding_refs=e['finding_refs'], claim_handles=local_claims, evidence_ids=sorted(evidence),
                qualifier_ids=(), finding_boundaries=bounds, adopted_uses=uses,
                facet_requirements=[facet_view(f) for f in req['facets']],
                incomplete={k: check[k] for k in ('missing_facets', 'unknown_facets', 'missing_calculation_slots')},
                explanation=e['explanation'], assertion_ceiling=req['assertion_ceiling'],
                required_calculation_slots=req['required_calculation_slots'],
                **({'evidence_relations': [{k: relation[k] for k in ('judgment_ref', 'source_ref',
                    'locator_indexes', 'relation', 'assertion_ceiling')} |
                    ({'source_fact_ref': relation['source_fact_ref']} if relation.get('source_fact_ref') else {}) for relation in relations
                    if ref_key(relation['judgment_ref']) in reached]} if reviewed else {})))
            parent_items.setdefault((company, item.parent_requirement_id), []).append(item.item_id)
    explanations = ()
    for entry in unavailable:
        # No synthetic finding, claim, citation or accepted commit for a missing firm.
        # Attach the gap to the shared question, or to the report if it has no peer.
        item = entry['item_id']
        shared = any(c['item_id'] == item for c in claims.values())
        identifier = 'qual-' + stable_sha256([spec.digest, entry])[:32]
        detail = f"{entry['company_id']} 未取得可核对的资料，无法回答“{entry['question']}”中涉及该公司的部分，也无法据此比较。"
        qualifiers[identifier] = dict(qualifier_id=identifier, mandatory=True, applies_to_refs=[],
            company_ids=[], item_ids=[item] if shared else [], requirement=dict(detail=detail, refs=[],
            reason_code='MISSING_EVIDENCE' if shared else 'SOURCE_BOUNDARY'))
    if reviewed and not claims:
        errors.append('NO_ADOPTED_FINDING_FOR_PARTIAL_REPORT')
    if reviewed:
        from finresearch.workflow.writing.context_author_explanations import build_explanations
        extra_qualifiers, explanations = build_explanations(units, claims, records, relations, bindings, contexts)
        qualifiers.update(extra_qualifiers)
    # Retain each original boundary identity and its actual applicability.
    active_q, boundary_groups = {}, {}
    claim_closures = {h: _closure((c['claim_ref'],), records, relations) for h, c in claims.items()}
    for identifier, q in sorted(qualifiers.items()):
        applicable = []
        for h, c in claims.items():
            if qualifier_applies(q, c, claim_closures[h], True if reviewed else writing_policy):
                applicable.append(h); c['qualifier_ids'].append(identifier)
        applicable_units = [u for u in units if (not q['company_ids'] or u.company_id in q['company_ids'])
            and (not q['item_ids'] or u.item_id in q['item_ids'])]
        if not applicable and (not applicable_units or q['applies_to_refs'] and not q['item_ids']):
            continue
        # A mandatory item limitation can cite a reviewed card which is not a
        # selectable author claim. Preserve its accepted provenance for citation
        # checking, without adding a claim or exposing archive text in messages.
        provenance = _closure((*q['requirement'].get('refs', ()), *q['applies_to_refs']), records, relations)
        if any(accepted_payloads.get(k) != r['payload'] for k, r in provenance.items()):
            raise ValueError('C5限定来源不等于原接受成果闭包')
        used_records.update(provenance)
        active_q[identifier] = q
        allow_shared = shared_boundary(q, writing_policy)
        scope = (tuple(applicable), tuple(q['company_ids']), tuple(q['item_ids']), allow_shared)
        boundary_groups.setdefault(scope, []).append(q)
    boundaries = {}
    for index, (scope, qs) in enumerate(sorted(boundary_groups.items()), 1):
        boundaries['b' + str(index).zfill(4)] = {'qualifier_ids': [q['qualifier_id'] for q in qs],
            'original_requirements': qs, 'applicable_claim_handles': list(scope[0]),
            'company_ids': list(scope[1]), 'item_ids': list(scope[2]), 'allow_document_scope': scope[3]}
    for c in claims.values():
        c['evidence_ids'] = sorted(set(c['evidence_ids']))
        c['required_boundary_handles'] = [h for h, b in boundaries.items()
            if set(b['qualifier_ids']) & set(c['qualifier_ids'])]
    units = [u.model_copy(update={'qualifier_ids': tuple(q for q, value in active_q.items()
        if (not value['company_ids'] or u.company_id in value['company_ids']) and (
            (not reviewed and writing_policy is None) or not value['item_ids'] or u.item_id in value['item_ids']) and (
            u.item_id in value['item_ids'] or any(ref_key(r) in _closure(u.finding_refs, records, relations)
                for r in value['applies_to_refs']) or not value['item_ids'] and not value['applies_to_refs']))}) for u in units]
    fulfillment = {company: assess_fulfillment(binding, units, claims, records, relations,
        commits[company], contexts[company], stop, active_q) for company, binding in bindings.items()}
    for company, report in fulfillment.items():
        if not report.author_ready:
            errors.extend(f'{company}:{o.parent_requirement_id}:{o.item_id or "PARENT"}:{o.kind}:{o.disposition}:{o.reason}'
                for o in report.outcomes if o.mandatory and o.disposition in {'MISSING', 'INVALID'})
            errors.extend(f'{company}:{parent}:PARENT_{status}' for parent, status in report.parent_statuses.items()
                          if status in {'OPEN', 'INVALID'})
    obligations = []
    def require(company, parent, item, slot, origin):
        identity = {'company': company, 'parent': parent, 'item': item, 'slot': slot, 'origin': origin}
        if company in fulfillment:
            outcome = next(o for o in fulfillment[company].outcomes if o.kind == 'CALCULATION'
                and o.parent_requirement_id == parent and o.item_id == item and o.calculation_slot == slot)
            definition = next(c for c in bindings[company].compiled.calculations if c.calculation_slot == slot)
            disposition = 'REACHABLE' if outcome.disposition == 'SATISFIED' else (
                'MISSING' if outcome.disposition == 'INVALID' else outcome.disposition)
            unusable = []
            for ref in outcome.unusable_calculation_refs:
                calc = records[ref_key(ref)]['payload']['calculation']
                unusable.append({'record_ref': ref.model_dump(mode='json'), 'slot': slot,
                    **{k: calc[k] for k in ('company_id', 'comparison_period', 'status', 'errors', 'output_unit')}})
            obligations.append(NumberObligation(obligation_id='obligation-' + stable_sha256(identity)[:24],
                company_id=company, parent_requirement_id=parent, item_id=item, calculation_slot=slot,
                period=definition.period, output_unit=definition.output_unit, origin=origin,
                allowed_claim_handles=outcome.allowed_claim_handles, number_slot_ids=outcome.number_slot_ids,
                disposition=disposition, unusable_refs=outcome.unusable_calculation_refs,
                unusable_calculations=unusable,
                limited_qualifier_ids=tuple(x.qualifier_id for x in outcome.calculation_limitations)))
            return
        period, unit = _slot_shape(protocol, slot)
        matching, numbers, unusable, unusable_calculations, values = [], [], [], {}, set()
        for h, c in claims.items():
            if c['company_id'] != company or c['item_id'] not in parent_items[(company, parent)] or item and c['item_id'] != item:
                continue
            reached = _closure((c['claim_ref'],), records, relations)
            for r in reached.values():
                p = r['payload']
                if p['kind'] != 'CALCULATION' or p['slot'] != slot:
                    continue
                calc = p['calculation']
                if (calc['company_id'] != company or calc['comparison_period'] != period or
                        calc['output_unit'] != unit or calc['formula_id'] != protocol['calculation_slots_per_company'][slot]['formula']
                        or calc['formula_version'] != protocol['formula_version']
                        or calc['currency'] != 'CNY' or calc['statement_scope'] != 'CONSOLIDATED'):
                    errors.append(f'{company}:{slot}:NUMBER_CONTEXT_MISMATCH'); continue
                if calc['status'] == 'VALID':
                    matching.append(h); numbers.append(_number(r)['number_slot_id'])
                    values.add(calc['value'])
                else:
                    unusable.append(r['ref'])
                    unusable_calculations[ref_key(r['ref'])] = {'record_ref': r['ref'], 'slot': slot,
                        **{k: calc[k] for k in ('company_id', 'comparison_period', 'status', 'errors', 'output_unit')}}
        if len(values) > 1:
            errors.append(f'{company}:{slot}:CONTRADICTORY_NUMBER_MAPPING')
        # A noncomparable calculation may be described only with an explicit
        # accepted limited item, never replaced with a made-up ordinary value.
        explicit = bool(unusable) and all(u.status != 'ANSWERED' for u in units if u.company_id == company
            and u.parent_requirement_id == parent and (item is None or u.item_id == item))
        disposition = 'REACHABLE' if numbers else 'EXPLICIT_NONCOMPARABLE' if explicit else 'MISSING'
        if disposition == 'MISSING':
            errors.append(f'{company}:{parent}:{item or "PARENT"}:{slot}:REQUIRED_NUMBER_UNREACHABLE')
        obligations.append(NumberObligation(obligation_id='obligation-' + stable_sha256(identity)[:24],
            company_id=company, parent_requirement_id=parent, item_id=item, calculation_slot=slot,
            period=period, output_unit=unit, origin=origin, allowed_claim_handles=sorted(set(matching)),
            number_slot_ids=sorted(set(numbers)), disposition=disposition, unusable_refs=unusable,
            unusable_calculations=list(unusable_calculations.values())))
    for (company, parent), items in sorted(parent_items.items()):
        requirement = next(r for r in spec.answer_requirements if r.requirement_id == parent)
        if company in bindings:
            compiled = bindings[company].compiled
            slots = next(r.selected_calculation_slots for r in compiled.parent_resolutions if r.requirement_id == parent)
            for slot in slots if requirement.mandatory else ():
                require(company, parent, None, slot, 'FROZEN_PARENT_TEMPLATE')
        else:
            for slot in protocol['question_calculation_slots'][requirement.kind] if requirement.mandatory else ():
                require(company, parent, None, slot, 'FROZEN_PROTOCOL')
        for item in items:
            if company in bindings:
                definition = next(i for i in bindings[company].compiled.items if i.item_id == item)
                slots = definition.required_calculation_slots if definition.mandatory else ()
            else:
                slots = requirements[(company, item)]['required_calculation_slots']
            for slot in slots:
                require(company, parent, item, slot, 'FROZEN_ITEM_REQUIREMENT')
    from finresearch.contracts.context_quality_v2 import SourceSlice
    source_objects = {k: [SourceSlice.model_validate(s) for s in v['sources']] for k, v in source_specs.items()}
    from finresearch.workflow.writing.context_writer_facts import adopted_note_quotes
    adopted_quotes = adopted_note_quotes(contexts, bindings, units, source_objects)
    for entry in adopted_quotes:
        quote = entry['quote']; identifier = quote['quote_id']
        source_specs[identifier] = {'kind': 'QUOTE', 'issuer': quote['issuer'], 'sources': entry['sources']}
        source_objects[identifier] = [SourceSlice.model_validate(s) for s in entry['sources']]
        units = [u.model_copy(update={'evidence_ids': tuple(sorted(set(u.evidence_ids) | {identifier}))})
            if (u.company_id, u.item_id) == (entry['company_id'], entry['item_id']) else u for u in units]
    texts, parts = _directory([s for ss in source_objects.values() for s in ss])
    directory = {k: {'kind': source_specs[k]['kind'], 'issuer': source_specs[k]['issuer'],
        'range_parts': [{'origin': s.origin.model_dump(mode='json'), 'parts': parts(s)} for s in ss],
        'raw_sha256': hashlib.sha256('\n'.join(s.text for s in ss).encode()).hexdigest()}
        for k, ss in source_objects.items()}
    # The archive retains exact accepted disclosure statements. In the minimal
    # input they are represented by the exact adopted source, without repetition.
    for c in claims.values():
        p = records[ref_key(c['claim_ref'])]['payload']
        if p['kind'] == 'PHENOMENON' and p['phenomenon_type'] == 'DISCLOSURE':
            matches = [i for i in c['evidence_ids'] if p['statement'].endswith(
                '\n'.join(s.text for s in source_objects[i]))]
            if not matches:
                errors.append(c['item_id'] + ':DISCLOSURE_WITHOUT_EXACT_ADOPTED_TEXT')
            else:
                matches.sort()
                raw = '\n'.join(s.text for s in source_objects[matches[0]])
                c['exact_source'] = {'prefix': p['statement'][:-len(raw)], 'evidence_id': matches[0]}
                del c['statement']
    if reviewed:
        for number in obligations:
            if number.disposition == 'EXPLICIT_NONCOMPARABLE' and not any(
                    e.company_id == number.company_id and e.parent_requirement_id == number.parent_requirement_id
                    and (number.item_id is None or e.item_id == number.item_id)
                    and e.calculation_ref in number.unusable_refs for e in explanations):
                errors.append(number.obligation_id + ':NONCOMPARABLE_WITHOUT_SCOPED_EXPLANATION')
    derived_obligations = ()
    if reviewed:
        from finresearch.workflow.writing.context_author_amounts import amount_obligations
        derived_obligations = amount_obligations(bindings, fulfillment, claims, errors)
    obligation_type = ReviewedAuthorObligations if reviewed else AuthorObligations
    obligation = obligation_type(numbers=obligations, item_keys=[u.company_id + ':' + u.item_id for u in units],
        allowed_claim_handles=list(claims), required_boundary_handles=list(boundaries), allowed_evidence_ids=sorted(directory),
        **({'explanations': explanations, 'derived_amounts': derived_obligations} if reviewed else {}))
    required_numbers = sorted(single_observation_slots | {s for o in (*obligations, *derived_obligations) for s in o.number_slot_ids})
    facts = {}
    if writing_policy is not None:
        from finresearch.workflow.writing.context_writer_facts import fact_catalog
        facts = fact_catalog(contexts, commits, claims, records, relations, units, errors)
    citation_ranges = {}
    if any(binding.scope_reviews for binding in bindings.values()):
        for claim in claims.values():
            regions = {s.origin.model_dump_json(): s.origin.model_dump(mode='json')
                for identifier in claim['evidence_ids'] for s in source_objects[identifier]}
            citation_ranges[stable_sha256(claim['claim_ref'])] = list(regions.values())
    scope_coverage = []
    from finresearch.workflow.evidence.context_scope import adopted_report_coverage, scope_completion
    for company, binding in bindings.items():
        for review in binding.scope_reviews:
            unit = next(u for u in units if u.company_id == company and u.item_id == review.item_id)
            coverage = adopted_report_coverage(review, next(r for r in contexts[company]['registry']['requirements']
                if r['item_id'] == review.item_id),
                contexts[company]['registry'], unit, source_objects)
            coverage = scope_completion(coverage, fulfillment[company].outcomes)
            scope_coverage.append(dict(coverage, company_id=company))
            if coverage['coverage_status'] == 'MISSING':
                errors.append(company + ':' + review.item_id + ':REPORT_YEAR_SCOPE_MISSING')
    quote_catalog = {'q' + str(i).zfill(4): {'evidence_id': identifier,
                'kind': entry['kind'], 'item_keys': [u.company_id + ':' + u.item_id for u in units
                    if identifier in u.evidence_ids]} for i, (identifier, entry) in enumerate(
                        ((k, v) for k, v in sorted(directory.items()) if v['kind'] == 'QUOTE'), 1)}
    from finresearch.workflow.writing.context_writer_facts import required_note_quotes
    required_quotes = required_note_quotes(facts, quote_catalog, source_objects, units, errors)
    limited_item_roots = [{'company_id': company, 'item_id': outcome.item_id,
        **contexts[company]['verified_limited_item_roots'][outcome.item_id]}
        for company, report in fulfillment.items() for outcome in report.outcomes
        if outcome.kind == 'ASSERTION_BOUNDARY' and outcome.limited_root_proof_sha256 is not None]
    handoff = AuthorHandoff(input_revision=stop['research_revision'], spec_sha256=spec.digest,
        source_lock_sha256=source_lock_sha256, protocol_sha256=stable_sha256(protocol),
        stop_sha256=stable_sha256(stop), accepted_commits_sha256=stable_sha256(commits),
        writing_units=units, obligations=obligation, catalog={'statements': claims, 'boundaries': boundaries,
            'qualifiers': active_q, 'required_number_slot_ids': required_numbers,
            **({'writing_policy': writing_policy} if writing_policy is not None else {}),
            **({'facts': facts} if facts else {}),
            **({'required_quotes': required_quotes} if required_quotes else {}),
            'required_boundary_handles': list(boundaries), 'quotes': quote_catalog},
        source_directory=directory, text_directory=texts,
        preflight={'accepted': not errors, 'errors': sorted(set(errors)),
            **({'scope_coverage': scope_coverage} if scope_coverage else {}),
            **({'limited_item_roots': limited_item_roots} if limited_item_roots else {}),
            **({'citation_ranges': citation_ranges} if citation_ranges else {}),
            **({'adopted_note_quotes': adopted_quotes} if adopted_quotes else {}),
            **({'requirement_fulfillments': {c: r.model_dump(mode='json') for c, r in fulfillment.items()}}
               if fulfillment else {}),
            'authority': 'STRUCTURAL_FEASIBILITY_NOT_SEMANTIC_CERTIFICATION',
            'required_numbers': len(obligations) + len(derived_obligations), 'items': len(units)})
    archive = {'spec': spec_raw, 'protocol': protocol, 'stop': stop, 'commits': commits,
        'requirements': list(requirements.values()), 'records': [used_records[k] for k in sorted(used_records)],
        'relations': relations}
    return handoff, archive


def project(handoff, archive, limits, *, message_format=None, share_writer_text=True):
    """Actual wrappers/schema/identity are measured together; never truncate."""
    from finresearch.workflow.writing.quality_native_writer import WIRE, PROMPT as NATIVE_PROMPT
    from finresearch.workflow.writing.quality_final import ORGANIZATIONAL_HEADINGS
    h = handoff.model_dump(mode='json')
    payload = {'question': archive['spec']['request']['question'], 'objective': archive['spec']['confirmed_goal'],
        'scope': archive['spec']['scope'], 'planning_context': archive.get('planning_context'),
        'protocol_limits': archive['protocol']['limits'],
        'research_answers': archive['stop'].get('research_answers', []), 'stop_detail': archive['stop']['stop_detail'],
        'writing_units': copy.deepcopy(h['writing_units']), 'author_obligations': h['obligations'],
        'writer_catalog': h['catalog'], 'source_directory': h['source_directory'], 'text_directory': h['text_directory']}
    if handoff.preflight.get('scope_coverage'):
        payload['scope_coverage'] = handoff.preflight['scope_coverage']
    limited_roots = {(entry['company_id'], entry['item_id']): entry for entry in handoff.preflight.get(
        'limited_item_roots', ())}
    for unit in payload['writing_units']:
        if limit := limited_roots.get((unit['company_id'], unit['item_id'])):
            unit['unanswered_limit'] = {k: limit[k] for k in ('reason', 'detail')}
    leaf_coverage = {company: proof['roots'] for company, commit in archive['commits'].items()
                     if (proof := commit['accepted_analysis']['context_acceptance'].get('planning_leaf_adoption'))}
    if leaf_coverage:
        payload['planning_leaf_coverage'] = leaf_coverage
        payload['planning_leaf_answers'] = {company: archive['commits'][company]['accepted_analysis']
            ['context_acceptance']['planning_leaf_adoption']['leaves'] for company in leaf_coverage}
    for unit in payload['writing_units']:
        for b in unit['finding_boundaries']:
            b.pop('known_facts')  # already present as a claim or exact source
    required_slots = handoff.catalog['required_number_slot_ids']
    checklist = {'must_display_calculations': [o.model_dump(mode='json') for o in handoff.obligations.numbers
                                                if o.disposition != 'ALLOWED_LIMITED'],
        'must_express_boundary_handles': list(handoff.obligations.required_boundary_handles)}
    unavailable = [o.model_dump(mode='json') for o in handoff.obligations.numbers if o.disposition == 'ALLOWED_LIMITED']
    if unavailable:
        checklist['unavailable_calculations'] = unavailable
    if isinstance(handoff.obligations, ReviewedAuthorObligations):
        checklist['must_explain_noncomparable'] = [e.model_dump(mode='json') for e in handoff.obligations.explanations]
        checklist['must_display_adopted_amounts'] = [o.model_dump(mode='json') for o in handoff.obligations.derived_amounts]
    patterns = [r'\{\{number:' + s + r':[0-4]\}\}' for s in required_slots]
    patterns.extend(r'\{\{boundary:(?:b[0-9]+,)*' + b + r'(?:,b[0-9]+)*\}\}'
        for b in handoff.obligations.required_boundary_handles)
    facts = handoff.catalog.get('facts', {})
    if facts:
        checklist['must_express_reviewed_facts'] = facts
        patterns.extend(r'\{\{fact:' + f + r'\}\}' for f in facts)
    required_quotes = handoff.catalog.get('required_quotes', {})
    if required_quotes:
        checklist['must_display_complete_quotes'] = required_quotes
        for obligation in required_quotes.values():
            if obligation['quote_handles']:
                patterns.append(r'\{\{quote:(?:' + '|'.join(obligation['quote_handles']) + r')\}\}')
    schema = {'type': 'object', 'additionalProperties': False,
        'required': ['wire_contract', 'final_revision', 'final_packet_sha256', 'paragraphs'],
        'allOf': [{'properties': {'paragraphs': {'contains': {'properties': {'text': {'pattern': p}},
            'required': ['text']}}}} for p in patterns],
        'properties': {'wire_contract': {'const': WIRE}, 'final_revision': {'const': handoff.input_revision},
            'final_packet_sha256': {'const': stable_sha256(archive)},
            'paragraphs': {'type': 'array', 'minItems': 1, 'items': {'type': 'object', 'additionalProperties': False,
                'required': ['paragraph_id', 'text'], 'properties': {'paragraph_id': {'type': 'string', 'minLength': 1},
                    'text': {'type': 'string', 'minLength': 2}, 'boundary_scope': {'enum': ['PARAGRAPH', 'DOCUMENT']},
                    'optional_heading': {'enum': [None, *sorted(set(ORGANIZATIONAL_HEADINGS) |
                        {u.question for u in handoff.writing_units})]}}}}}}
    manifest = {'role': 'WRITER', 'state': 'PREPARED_NOT_SENT', 'claim_handles': list(handoff.obligations.allowed_claim_handles),
        'evidence_ids': list(handoff.obligations.allowed_evidence_ids), 'text_ids': sorted(handoff.text_directory),
        'boundary_handles': list(handoff.obligations.required_boundary_handles), 'number_slot_ids': required_slots}
    old_scope = '有综合判断的问项仅提供JUDGMENT成文句柄；底层现象和原文是它的核验依据，不是另一个待重复分析的结论。'
    if NATIVE_PROMPT.count(old_scope) != 1:
        raise ValueError('C5所依赖的旧作者语法提示已变化，需重新审阅适配')
    prompt = NATIVE_PROMPT.replace(old_scope,
        '综合判断及其真实闭包已由分析冻结；闭包以外有独立作用的现象仍提供成文句柄，须保留其必要数字和边界。')
    # Examples and syntax stay with the legacy grammar; C6 will execute and
    # validate it. Slices are claim evidence, never a legacy COMPLETE QUOTE.
    prompt = prompt.replace('目录authoring_examples展示实际可用的语法，不是文章模板。',
        '目录中的实际命题、数字槽和边界身份约束标记，不得猜测其他句柄。')
    prompt += ('\n正文给普通读者看。首段直接回答原问题中能确认的部分，把同一观点合并成自然段，'
               '引用紧跟相关句子。可比数字解释变化，不把大类收入分摊给单品，不按舍入同比倒推上年原值。'
               '在相应段落用一句话说明缺哪一年、哪一项和影响，不把取材指令当标题，不重复罗列核验过程。'
               '单个金额直接写公司、年度、报表项目和带引用的金额。不要描述内部的观察卡、锚点、目录、'
               '登记动作、槽位或问项。遵守全部引用和边界标记，保留必须披露的局限，不额外渲染技术过程。')
    if payload['stop_detail'].get('sample_coverage'):
        prompt += ('\n各问题的公司覆盖范围见 stop_detail.sample_coverage。只写有证据支持的公司，'
                   '未取得资料不代表表现差，不能对缺资料的公司做高低比较或排名。样本数量由程序标注。')
    if leaf_coverage:
        prompt += ('\nplanning_leaf_answers按公司和原叶交付已采用的定性结论、核验数值与来源。'
                   'planning_leaf_coverage标出仍未采用必需证据的叶；正文数字和引用遵守原写作目录。')
    if any(q.get('policy') == 'adopted-product-note-1' for q in handoff.preflight.get('adopted_note_quotes', ())):
        prompt += ('\n已核对的分产品变动说明可以用目录内完整quote呈现披露同比。保留约数和公司归因，'
                   '先用自己的话概括差异，必要时只引一次。禁止根据同比推算上年原表金额。')
    if any(c.get('number_policy') == NUMBER_POLICY for c in handoff.catalog['statements'].values()):
        prompt += ('\n候选数字目录区分已验证OBSERVATION金额与REGISTERED_CALCULATION结果；'
            '各槽保留实际数值、元/比例格式、公司与period及程序来源归因。'
            '观察值金额不是新计算。仅选本claim的槽，不能从其他单年claim借数字拼出比较。'
            '各槽source_ids连接原文目录的精确范围；REGISTERED_NUMERIC_SOURCE只核验数值来源，不是完整QUOTE许可。'
            'period_scope是该接受命题的可用年份域，不代表作者获得首次创造经营结论的权限。')
        prompt += ('\nmust_explain_noncomparable逐项绑定原登记计算、原因及局部qualifier身份。'
            '在相应boundary文字中说明具体指标、原不可比原因和不能给出常规数值的后果；'
            '不能只写“资料不足”或“存在限制”。不要把review自由文字写成新事实。'
            'writing_units.evidence_relations保留实际支持/削弱/反驳关系，只说明原接受依据作用，不是独立因果认证。')
        if handoff.obligations.derived_amounts:
            prompt += ('\nADOPTED_EVIDENCE_AMOUNT仅来自C4已接受附件，不是OBSERVATION或新计算。'
                '各槽binding_id、原EVIDENCE、财务期间、表头单位与source_ids固定；只选本claim槽。'
                'must_display_adopted_amounts中REACHABLE项须在对应问项正文实际使用数字标记，'
                '不能用引用原文、裸金额或其他数值替代。重要应付余额不代表全体账龄分布或付款流量。')
    if facts:
        prompt += ('\n本次facts目录是已审阅、已实际采用完整来源的有限短事实。'
            '在allowed_claim_handles中的claim文字内使用{{fact:f0001}}插入对应完整事实，再以claim结束。'
            '这些事实须在正文实际表达，不能只提资料完整或省略续页内容；不得猜测新的fact句柄。')
    if handoff.preflight.get('scope_coverage'):
        prompt += ('\nscope_coverage给出各问项已核准的资料范围、来源年度与比较期间。'
            '可从source目录选取完整引文，精确展示已采用附注中的比例。')
    if limited_roots:
        prompt += ('\nwriting_units.unanswered_limit是原问的程序留档。用本问的现有边界说明为何未回答，'
                   '无可采纳事实、数字或引用，不能补写结论。')
    if unavailable:
        prompt += ('\nunavailable_calculations所列义务只有已采用的适用范围，按limited_qualifier_ids说明缺项。'
                   '报告仍可写已核实的独立事实。不得写入这些槽的数值、推导方向或用其他口径替代。')
    if required_quotes:
        prompt += '\nmust_display_complete_quotes每项必须选择一个本问项允许的完整quote标记。仅表达定性事实或分母不能替代原文必要比例。保留原数字槽、实际命题及局部边界。'
    messages = [{'role': 'system', 'content': prompt + '\n' + PROMPT + '\n严格JSON schema：' + encoded(schema)},
        {'role': 'user', 'content': encoded({'binding': {'final_revision': handoff.input_revision,
            'final_packet_sha256': stable_sha256(archive)}, 'final_author_checklist': checklist, 'projection': payload})}]
    from finresearch.workflow.projection.role_context import compact_messages
    if isinstance(handoff.obligations, ReviewedAuthorObligations):
        from finresearch.workflow.projection.context_role_view import (
            SCHEMA_KEY, VERSION, WRITER_TEXT_SCHEMA_KEY, compact_role_messages,
        )
        schema[SCHEMA_KEY] = VERSION
        if share_writer_text and message_format is not None:
            schema[WRITER_TEXT_SCHEMA_KEY] = True
        messages[0]['content'] = prompt + '\n' + PROMPT + '\n严格JSON schema：' + encoded(schema)
        messages = compact_role_messages(messages, 'WRITER', message_format)
    else:
        messages = compact_messages(messages, message_format)
    measurement = measure_messages(messages, limits)
    status = 'AUTHOR_HANDOFF_INCOMPLETE' if not handoff.preflight['accepted'] else (
        'READY' if measurement['fits'] else 'CONTEXT_INSUFFICIENT')
    identity = AuthorProjectionIdentity(input_revision=handoff.input_revision, handoff_sha256=stable_sha256(h),
        archive_sha256=stable_sha256(archive), obligations_sha256=stable_sha256(h['obligations']),
        projection_sha256=stable_sha256(payload), manifest_sha256=stable_sha256(manifest),
        schema_sha256=stable_sha256(schema), messages_sha256=stable_sha256(messages), rules_sha256=stable_sha256(RULES))
    result = {'status': status, 'execution_enabled': False, 'identity': identity.model_dump(mode='json'),
        'manifest': manifest, 'payload': payload, 'schema': schema, 'messages': messages, 'measurement': measurement,
        'limits': limits.model_dump(mode='json'), 'rules': RULES}
    if message_format is not None:
        result['message_format'] = message_format
    return result


@dataclass(frozen=True)
class PreparedAuthorHandoff:
    status: str
    artifact_id: str
    artifact: dict
    execution_enabled: bool = False


def _assemble(assembler, *, message_format=None, share_writer_text=True):
    session, sources = assembler.session, assembler.sources
    if session.runtime.live_enabled or not session.codec.quality:
        raise ValueError('C5仅允许显式离线质量交接')
    spec = sources.validate_session(session)
    return _assemble_verified(assembler, spec, message_format=message_format, share_writer_text=share_writer_text)


def rebuild_published_handoff(assembler, *, message_format=None, share_writer_text=True):
    """Read-only reconstruction of an already committed publication.

    It does not grant execution, reset terminal status or create a new freeze.
    The caller holds the session lock, and normal role invocation still uses
    the original execution lifecycle guard.
    """
    session, sources = assembler.session, assembler.sources
    if assembler.ledger.get('publication') is None:
        raise UnsafeResume('Published C5 review requires the original finalized publication')
    spec = sources.validate_published_session(session)
    return _assemble_verified(assembler, spec, message_format=message_format, share_writer_text=share_writer_text)


def verified_analysis_materials(session, sources, spec, *, stop=None):
    """Read original accepted C4/CAS inputs, without requiring a stopped run.

    Caller owns the session lock and its lifecycle check. Both pre-stop
    readiness and C5 use this exact reader; no receipt is resent or upgraded.
    """
    from finresearch.workflow.candidates.context_repair_ingress import semantic_context
    revision = session.store.revision
    commits, contexts = {}, {}
    unavailable = (stop or {}).get('stop_detail', {}).get('unavailable_items', ())
    absent = {entry['company_id'] for entry in unavailable}
    if absent:
        from finresearch.workflow.orchestration.unified_research import unavailable_items
        from finresearch.workflow.orchestration.incremental_updates import company_fingerprint
        first = session.store.first_pass_result('first-pass-' + spec.digest[:32])
        original = first['company_results'] if first else []
        if (stop['status'] != 'LIMITED_READY_FOR_WRITER'
                or unavailable_items(spec, original) != unavailable
                or unavailable_items(spec, stop['company_results']) != unavailable):
            raise UnsafeResume('缺资料的问项与原任务首轮取材记录不一致')
        for row in original:
            company = row['company_id']
            if company in absent and (session.store.latest_quality_commit(company) or
                    row['measurement']['absent_material_sha256'] != company_fingerprint(session.store, company)):
                raise UnsafeResume('公司已有新资料或分析，不能沿用原缺项')
    for company in spec.scope.companies:
        if company in absent or not any(company in i.company_ids for i in spec.answer_items):
            continue
        commit = session.store.latest_quality_commit(company)
        if not commit or commit['accepted_analysis'].get('contract_revision') != 'context_analysis_1':
            raise ValueError('C5要求全部适用公司有当前C4实际接受包，禁止混用旧合同')
        accepted = AcceptedContextAnalysisEnvelope.model_validate(commit['accepted_analysis'])
        limited_roots = {}
        with session.store.transaction() as conn:
            _, context = verify_context_commit(session.store, conn, accepted,
                limited_roots=limited_roots, return_context=True)
        assigned = {m.local_id: {'record_id': 'rec-' + stable_sha256({'task': session.store.task()['manifest']['task_id'],
            'operation': accepted.response.proposal.operation_id, 'local': m.local_id})[:32], 'version': 1,
            'kind': m.payload.kind} for m in accepted.response.proposal.mutations if m.operation == 'CREATE'}
        if (assigned != commit['result']['assigned_refs'] or
                remap(accepted.response.model_dump(mode='json'), assigned) != commit['evaluations']):
            raise UnsafeResume('C5提交回写不等于可靠接受包')
        commits[company] = commit
        # The actual transport identity/receipt was verified above. Finance
        # consumes its complete semantic C3, including activation and coverage.
        contexts[company] = semantic_context(context)
        if limited_roots:
            contexts[company] = dict(contexts[company], verified_limited_item_roots=limited_roots)
    current, relations = session.store.current_view(), session.store.relations()
    from finresearch.workflow.orchestration.material_executor import content_fingerprint
    from finresearch.workflow.projection.quality_projection import project_qualifiers
    for company, commit in commits.items():
        packet = session.codec.packet.model_validate(contexts[company]['canonical_packet'])
        if commit['evaluated_material_sha256'] != content_fingerprint(packet.records):
            raise UnsafeResume('C5已评价材料指纹不等于原接受资料')
        expected_qualifiers = project_qualifiers(commit['evaluations'],
            {r.ref.record_id: r for r in current}, relations,
            writing_policy=commit['accepted_analysis']['context_acceptance'].get('writing_policy'),
            finding_boundaries=remap(commit['accepted_analysis']['context_acceptance']['finding_boundaries'],
                                     commit['result']['assigned_refs']))
        if expected_qualifiers != commit['qualifiers']:
            raise UnsafeResume('C5限定不等于原接受成果的实际适用范围')
    if session.store.revision != revision:
        raise CommitConflict('C4材料复验期间research revision变化')
    return current, relations, commits, contexts


def _assemble_verified(assembler, spec, *, message_format=None, share_writer_text=True):
    """Common immutable C4/C5 projection after the caller's lifecycle check."""
    session, sources = assembler.session, assembler.sources
    if session.research_control is None:
        raise ValueError('C5需要原研究控制与预算')
    state = session.research_control.cursor.load()
    if state['phase'] != 'STOPPED' or state['result']['status'] not in {'READY_FOR_WRITER', 'LIMITED_READY_FOR_WRITER'}:
        raise ValueError('C5作者不能消费未合法停止的研究')
    revision = session.store.revision
    if state['expected_revision'] != revision or state['result']['research_revision'] != revision:
        raise CommitConflict('C5停止revision过期')
    current, relations, commits, contexts = verified_analysis_materials(session, sources, spec, stop=state['result'])
    from finresearch.workflow.orchestration.context_profiles import REVIEWED_CONTEXT_PROFILE
    if getattr(sources.inputs, 'context_profile', None) == REVIEWED_CONTEXT_PROFILE:
        from finresearch.workflow.analysis.context_readiness import assess_readiness
        from finresearch.workflow.analysis.context_limited import project_limited_stop
        from finresearch.workflow.orchestration.material_executor import MaterialExecutor
        projected_stop = project_limited_stop(session, MaterialExecutor(session, sources), spec,
            current, commits, contexts, state['result'], state)
        if projected_stop != state['result']:
            raise UnsafeResume('C5程序有限证明不等于实际停止路由的重验结果')
        checked = assess_readiness(spec, [r.model_dump(mode='json') for r in current],
            relations, commits, contexts, sources.inputs.protocol,
            sources.inputs.path(sources.inputs.config_paths['protocol']).read_bytes().decode('utf-8'),
            state['result'], stable_sha256(sources.inputs.lock))
        if checked.handoff is None:
            raise ValueError('C5作者材料未就绪：' + '；'.join(checked.report.blockers))
        handoff, archive = checked.handoff, checked.archive
    else:
        handoff, archive = build_handoff(spec, [r.model_dump(mode='json') for r in current],
            session.store.relations(), commits, contexts, sources.inputs.protocol,
            sources.inputs.path(sources.inputs.config_paths['protocol']).read_bytes().decode('utf-8'), state['result'],
            stable_sha256(sources.inputs.lock))
    # Retain confirmed user constraints even though the full research log is omitted.
    archive['planning_context'] = session.store.get_confirmed_planning_context().model_dump(mode='json')
    projection = project(handoff, archive, assembler.limits, message_format=message_format,
                         share_writer_text=share_writer_text)
    return {'handoff': handoff.model_dump(mode='json'), 'archive': archive, 'projection': projection}


def prepare(assembler, *, message_format=None):
    with task_lock(assembler.session.directory / 'research.lock'):
        with task_lock(assembler.session.lock_path):
            artifact = _assemble(assembler, message_format=message_format)
            identifier = stable_sha256(artifact)
            atomic_artifact(assembler.session.directory / 'author_handoffs' / (identifier + '.json'), encoded(artifact))
            return PreparedAuthorHandoff(artifact['projection']['status'], identifier, artifact)


def load(assembler, identifier):
    from finresearch.workflow.projection.context_role_view import WRITER_TEXT_SCHEMA_KEY
    if len(identifier) != 64 or any(c not in '0123456789abcdef' for c in identifier):
        raise ValueError('C5交接ID非法')
    with task_lock(assembler.session.directory / 'research.lock'):
        with task_lock(assembler.session.lock_path):
            artifact = json.loads((assembler.session.directory / 'author_handoffs' / (identifier + '.json')).read_text(encoding='utf-8'))
            projection = artifact['projection']
            if stable_sha256(artifact) != identifier or artifact != _assemble(assembler,
                    message_format=projection.get('message_format'),
                    share_writer_text=projection['schema'].get(WRITER_TEXT_SCHEMA_KEY) is True):
                raise UnsafeResume('C5交接/消息/义务损坏或当前成果已变化')
            return PreparedAuthorHandoff(artifact['projection']['status'], identifier, artifact)
