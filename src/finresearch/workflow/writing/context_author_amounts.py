"""C5 selects immutable C4 attachments; it never first extracts an amount.

Replaying the deterministic binding is an equality check against the original
commit, not permission to replace or supplement that commit.
"""
from finresearch.contracts.context_analysis import DerivedAmountContextAcceptance, DerivedAmountAttribution
from finresearch.contracts.context_author import DerivedAmountObligation
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import remap
from finresearch.workflow.evidence.context_derived_amounts import derive_bindings
from finresearch.workflow.evidence.context_evidence import ref_key, _slice


def accepted_amounts(context, commit, plan):
    from finresearch.contracts.context_analysis import WritingContextAcceptance
    raw = commit['accepted_analysis']['context_acceptance']
    proof = (WritingContextAcceptance if 'writing_policy' in raw else DerivedAmountContextAcceptance).model_validate(raw)
    expected = derive_bindings(context['canonical_packet'], context['registry'], plan,
                              proof.evidence_uses, projection=context['projection'])
    if proof.derived_numeric_bindings != expected:
        raise ValueError('C5派生金额附件与原C4接受证明不符')
    roots = {stable_sha256(use.finding_ref.model_dump(mode='json')):
        remap(use.finding_ref.model_dump(mode='json'), commit['result']['assigned_refs'])
        for use in proof.evidence_uses}
    return proof.derived_numeric_bindings, roots, stable_sha256(proof.model_dump(mode='json'))


def select_amounts(amounts, roots, acceptance_sha256, company, item, dependencies, context, source_specs,
                   *, item_sources=None):
    selected, sources = [], set()
    for amount in amounts:
        if (amount.company_id, amount.item_id) != (company, item):
            continue
        if not any(ref_key(roots[k]) in dependencies for k in amount.finding_keys):
            continue
        if ref_key(amount.source_range.source_ref) not in dependencies:
            raise ValueError('C5附注金额原EVIDENCE不在当前已接受命题闭包')
        identifiers = []
        for region in amount.context_ranges:
            source = _slice(context['canonical_packet'], region)
            if ref_key(region.source_ref) not in (item_sources or dependencies):
                raise ValueError('C5金额表头/单位原文不在本问已采纳的证据中')
            identifier = 'amount-source-' + stable_sha256(source.model_dump(mode='json', exclude={'text'}))[:32]
            source_specs[identifier] = {'kind':'ADOPTED_AMOUNT_SOURCE', 'issuer':source.issuer,
                                        'sources':[source.model_dump(mode='json')]}
            identifiers.append(identifier)
        attribution = DerivedAmountAttribution(source_issuer=amount.source_issuer,
            source_issuers=(amount.source_issuer,),
            source_scope_sha256=stable_sha256([r.model_dump(mode='json') for r in amount.context_ranges]))
        selected.append({'number_slot_id':'derived-'+amount.binding_id[:32],
            'record_ref':amount.source_range.source_ref.model_dump(mode='json'),
            'company_id':amount.company_id, 'fiscal_year':amount.fiscal_year, 'period':[amount.fiscal_year],
            'metric_or_slot':amount.semantic_id, 'label':amount.label,
            'output_unit':amount.standard_unit, 'value':str(amount.standard_value), 'allowed_format':'AMOUNT_CNY',
            'source_kind':amount.source_kind, 'binding_id':amount.binding_id, 'rule_id':amount.rule_id,
            'acceptance_sha256':acceptance_sha256, 'source_ids':sorted(identifiers),
            'attribution':attribution.model_dump(mode='json')})
        sources.update(identifiers)
    return selected, sources


def amount_obligations(bindings, fulfillment, claims, errors):
    obligations = []
    for company, bound in bindings.items():
        if bound.amount_plan is None:
            continue
        for rule in bound.amount_plan.rules:
            item = next(i for i in bound.compiled.items if i.item_id == rule.item_id)
            if not rule.mandatory or not item.mandatory:
                continue
            facet = next((o for o in fulfillment[company].outcomes if o.kind == 'EVIDENCE_FACET'
                and o.item_id == rule.item_id and o.facet_id == rule.facet_id), None)
            if facet is None:  # frozen conditional facet is not currently required
                continue
            matches = [(h, s['number_slot_id']) for h, c in claims.items()
                if (c['company_id'], c['item_id']) == (company, rule.item_id)
                for s in c['number_slots'] if s.get('rule_id') == rule.rule_id
                and s.get('source_kind') == 'ADOPTED_EVIDENCE_AMOUNT']
            disposition = ('REACHABLE' if matches else
                'EXPLICIT_LIMITED' if facet.disposition == 'ALLOWED_LIMITED' else 'MISSING')
            if disposition == 'MISSING':
                errors.append(f'{company}:{rule.item_id}:{rule.rule_id}:REQUIRED_ADOPTED_AMOUNT_MISSING')
            obligations.append(DerivedAmountObligation(
                obligation_id='amount-obligation-'+stable_sha256(rule.model_dump(mode='json'))[:24],
                company_id=company, parent_requirement_id=item.parent_requirement_id, item_id=rule.item_id,
                facet_id=rule.facet_id, rule_id=rule.rule_id, semantic_id=rule.semantic_id, fiscal_year=rule.fiscal_year,
                allowed_claim_handles=sorted({h for h, _ in matches}),
                number_slot_ids=sorted({s for _, s in matches}), disposition=disposition))
    return tuple(obligations)


def writer_amounts(contexts, commits, catalog):
    """Checking view only; every slot must equal the frozen accepted attachment."""
    from finresearch.workflow.evidence.context_requirements import bound_analysis_requirements
    pool = {}
    for company, context in contexts.items():
        bound = bound_analysis_requirements(context['canonical_packet'], context)
        if bound is None:
            continue
        amounts, _, proof_sha = accepted_amounts(context, commits[company], bound.amount_plan)
        rules = {r.rule_id:r for r in bound.amount_plan.rules} if bound.amount_plan is not None else {}
        for a in amounts:
            pool[a.binding_id] = (a, rules[a.rule_id], proof_sha)
    result = {}
    for claim in catalog['statements'].values():
        for slot in claim['number_slots']:
            if slot.get('source_kind') != 'ADOPTED_EVIDENCE_AMOUNT':
                continue
            entry = pool.get(slot.get('binding_id'))
            if entry is None:
                raise ValueError('C6金额槽没有原C4已接受附件')
            a, rule, proof_sha = entry
            if (slot['acceptance_sha256'] != proof_sha or slot['number_slot_id'] != 'derived-'+a.binding_id[:32]
                    or slot['record_ref'] != a.source_range.source_ref.model_dump(mode='json')
                    or (slot['company_id'], slot['fiscal_year'], slot['metric_or_slot'], slot['output_unit'],
                        slot['allowed_format'], slot['value']) !=
                       (a.company_id, a.fiscal_year, a.semantic_id, a.standard_unit, 'AMOUNT_CNY', str(a.standard_value))):
                raise ValueError('C6金额槽与原C4值/单位/期间/来源身份不符')
            result[slot['number_slot_id']] = {'binding':a.model_dump(mode='json'),
                'rule':rule.model_dump(mode='json'), 'acceptance_sha256':proof_sha}
    return result
