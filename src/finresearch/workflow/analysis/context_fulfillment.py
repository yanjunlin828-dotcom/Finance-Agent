"""Pure, revision-bound outcomes from the verified C4 closure.

The caller replays the original C4 receipts/authority first. This module neither
accepts model permissions nor modifies a rule, graph, cursor, budget or stop.
P3 can reuse the same report before final STOPPED; C5 repeats it afterwards.
"""
from decimal import Decimal

from finresearch.contracts.context_requirements import (
    AnalysisRequirementBinding, CalculationLimitation, ProgramLimitedBoundary,
    ScopedFulfillment, RequirementFulfillmentReport)
from finresearch.contracts.leaf_analysis import LOCAL_REFINEMENT, TABLE_VALUES_ONLY
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.evidence.context_evidence import ref_key, acquisition_view

READY = frozenset({'SATISFIED', 'EXPLICIT_NONCOMPARABLE', 'ALLOWED_LIMITED'})


def accepted_closure(refs, records, relations=()):
    """Exact current versions only, including non-irrelevant judgment relations."""
    result, pending = {}, list(refs)
    while pending:
        ref = pending.pop()
        ref = ref.model_dump(mode='json') if hasattr(ref, 'model_dump') else ref
        key = ref_key(ref)
        if key in result:
            continue
        record = records.get(key)
        if record is None or record['lifecycle'] != 'CURRENT' or record['validation'] == 'REJECTED':
            raise ValueError('C5成果闭包缺失、STALE或被拒绝：' + str(key))
        result[key] = record
        pending.extend(references(record['payload']))
        if ref['kind'] == 'JUDGMENT':
            pending.extend(r['source_ref'] for r in relations
                           if r['judgment_ref'] == ref and r['relation'] != 'IRRELEVANT')
    return result


def number_slot_id(ref):
    return 'number-' + stable_sha256(ref)[:24]


def missing_calculation_inputs(ref, records):
    """A derived INCOMPARABLE cannot hide a registered MISSING_INPUT ancestor."""
    return tuple(r['ref'] for r in accepted_closure((ref,), records).values()
                 if r['payload']['kind'] == 'CALCULATION'
                 and r['payload']['calculation']['status'] == 'MISSING_INPUT')


def _refs(values):
    unique = {ref_key(v): v for v in values}
    return [unique[k] for k in sorted(unique)]


def noncomparable_reads(unit, records, context):
    """A verified failed ratio has a receipt but no usable numeric reference."""
    if unit.status != 'LIMITED':
        return {}
    receipts = {(r['actual_need']['calculation_slot'], r['failure_type'], r['content_sha256'])
                for r in context['canonical_packet'].get('material_results', ())
                if r['status'] == 'UNAVAILABLE' and r['actual_need']['kind'] == 'CALCULATION'
                and r['actual_need']['company_id'] == unit.company_id
                and unit.item_id in r['actual_need']['answer_item_ids']
                and r['failure_type'] in {'ZERO_DENOMINATOR', 'NEGATIVE_BASE', 'INCOMPARABLE'}}
    if not receipts:
        return {}
    result = {}
    for key, record in records.items():
        payload = record['payload']
        if payload['kind'] != 'CALCULATION' or record['lifecycle'] != 'CURRENT' or record['validation'] == 'REJECTED':
            continue
        calc = payload['calculation']
        digest = stable_sha256([dict(record_id=record['ref']['record_id'], payload=payload)])
        if (calc['company_id'] == unit.company_id and calc['value'] is None
                and (payload['slot'], calc['status'], digest) in receipts):
            result[key] = record
    return result


def _cited_table_values(unit, facet, context, records, relations):
    """Allow a limited numeric finding without promoting the accompanying table text to an adopted quote."""
    if ((context.get('analysis_ingress') or {}).get('schema') != LOCAL_REFINEMENT
            or unit.status != 'LIMITED' or not unit.qualifier_ids or facet['scope_kind'] != 'TABLE_CONTEXT'):
        return False
    closure = accepted_closure(unit.finding_refs, records, relations)
    observations = [r['payload']['observation'] for r in closure.values() if r['ref']['kind'] == 'OBSERVATION']
    years = set(context['canonical_packet']['spec']['scope']['fiscal_years'])
    slices = {stable_sha256(s['origin']): s for s in context['registry']['slices']}

    def supported(region):
        source = slices[stable_sha256(region)]
        cells = set(source['text'].split())
        by_metric = {}
        for obs in observations:
            if (obs['company_id'] == unit.company_id and obs['statement_scope'] == 'CONSOLIDATED'
                    and obs['value_status'] == 'OBSERVED' and obs['review_status'] in {'HUMAN_VERIFIED', 'SOURCE_CHECKED'}
                    and obs['document_id'] == region['document_id'] and obs['document_sha256'] == region['document_sha256']
                    and obs['raw_value_text'] in cells and any(e['pdf_page'] == region['pdf_page'] for e in obs['evidence_refs'])):
                by_metric.setdefault(obs['metric_id'], set()).add(obs['fiscal_year'])
        return any(years <= actual for actual in by_metric.values())

    return any(group and all(supported(region) for region in group) for group in facet['alternatives'])


def _adopted_leaf_limits(unit, accepted, workset):
    """Resolve the same item-owned limitations on the leaf and postorder wires."""
    adoption = accepted['context_acceptance'].get('planning_leaf_adoption')
    if adoption:
        if (adoption['planning_sha256'] == workset.get('planning_sha256')
                and adoption['company_id'] == unit.company_id):
            for leaf, result in adoption['leaves'].items():
                if result['answer_item_id'] == unit.item_id and result['answer']['status'] == 'LIMITED':
                    yield leaf, [result['answer']['limitation']], stable_sha256(result)
        return
    for trace in accepted['normalization_map']:
        if trace.get('kind') != 'ADOPTED_NODE_LIMITATIONS':
            continue
        if trace['item_id'] == unit.item_id:
            yield trace['root_id'], [trace['root_limitation']], stable_sha256(trace)
            for child in trace['children']:
                yield child['node_id'], child['limitations'], child['validation_sha256']
        for other in trace.get('other_item_roots', ()):
            summary = other['summary']
            if other['item_id'] == unit.item_id and summary['status'] == 'LIMITED':
                yield summary['node_id'], summary['limitations'], other['validation_sha256']


def _missing_input_receipt(definition, unit, commit, packet, qualifiers):
    """A failed registered read can close its own calculation, never supply a number."""
    workset = packet.get('planning_leaf_workset') or {}
    if unit.status != 'LIMITED' or not unit.explanation.strip() or workset.get('company_id') != unit.company_id:
        return None
    slot = definition.calculation_slot
    receipts = [r for r in packet['material_results'] if r['actual_need']['kind'] == 'CALCULATION'
                and r['actual_need']['company_id'] == unit.company_id
                and r['actual_need']['calculation_slot'] == slot
                and unit.item_id in r['actual_need']['answer_item_ids']]
    if not receipts or any(r['status'] != 'UNAVAILABLE' or r.get('refs')
            or r['actual_need']['formula_id'] != definition.formula_id
            or r.get('failure_type') != 'MISSING_REGISTERED_INPUT'
            or r['content_sha256'] != stable_sha256([]) for r in receipts):
        return None
    if any(r['lifecycle'] == 'CURRENT' and r['payload']['kind'] == 'CALCULATION'
           and r['payload']['slot'] == slot and r['payload']['calculation']['company_id'] == unit.company_id
           for r in packet['records']):
        return None
    failed = {r['actual_need']['local_id'] for r in receipts}
    for leaf, details, proof in _adopted_leaf_limits(unit, commit['accepted_analysis'], workset):
        if not any(row['company_id'] == unit.company_id and row['mandatory'] and row['kind'] == 'CALCULATION'
                   and row['state'] == 'MISSING' and failed.intersection(row['need_ids'])
                   for row in workset['leaf_evidence'].get(leaf, ())):
            continue
        for qid in unit.qualifier_ids:
            q = qualifiers[qid]
            if (q['company_ids'] == [unit.company_id] and q['item_ids'] == [unit.item_id]
                    and q['requirement']['reason_code'] in {'MISSING_EVIDENCE', 'SOURCE_BOUNDARY'}
                    and q['requirement']['detail'] in details):
                return CalculationLimitation(item_id=unit.item_id, qualifier_id=qid,
                    node_proof_sha256=stable_sha256([leaf, proof, receipts]))


def _calculation_limitations(definition, units, commit, context, stop, qualifiers):
    """Reuse C4 direct-child proofs already replayed by the common P3/C5 reader."""
    if (stop.get('status') != 'LIMITED_READY_FOR_WRITER'
            or not stop.get('writer_budget_available')
            or stop.get('pending_card_refs') or stop.get('unresolved_gaps')
            or stop.get('stop_detail', {}).get('remaining_proposed_needs')
            or commit['evaluations']['proposal']['needs']):
        return None
    packet = context['canonical_packet']
    if len(units) == 1:
        proof = _missing_input_receipt(definition, units[0], commit, packet, qualifiers)
        if proof:
            return 'ADOPTED_MISSING_CALCULATION_INPUT', proof
    workset = packet.get('planning_leaf_workset') or {}
    materials = workset.get('leaf_evidence', {})
    trace = next((r for r in commit['accepted_analysis']['normalization_map']
                  if r['kind'] == 'ADOPTED_NODE_LIMITATIONS'), None)
    if not trace or len(units) != 1 or any(u.status != 'LIMITED' or u.item_id != trace['item_id'] for u in units):
        return None
    unit, = units
    evaluation, = (r for r in commit['evaluations']['answer_item_evaluations'] if r['item_id'] == unit.item_id)
    if not any(q['reason_code'] == 'MISSING_EVIDENCE' for q in evaluation['limitation_requirements']):
        return None
    tree, = (t for t in workset['trees'] if t['answer_item_id'] == unit.item_id)
    leaves = {node['id'] for node in tree['nodes'] if node['kind'] == 'LEAF'}
    needs = {row['actual_need']['local_id']: row['actual_need'] for row in packet['material_results']}
    planned_slots = {needs[n]['calculation_slot'] for leaf in leaves for row in materials[leaf]
                     if row['kind'] == 'CALCULATION' for n in row['need_ids'] if n in needs}
    has_unmapped_calculation = any(row['kind'] == 'CALCULATION' and (
        not row['need_ids'] or any(n not in needs for n in row['need_ids']))
        for leaf in leaves for row in materials[leaf])
    slot = definition.calculation_slot
    explicit = slot in planned_slots or slot in unit.required_calculation_slots
    # A parent template can create registered preparation calculations that no
    # approved leaf answers with. They do not substitute for a missing input.
    if has_unmapped_calculation:
        return None
    # A requested calculation must carry an actual MISSING_INPUT, never
    # an unadopted valid result or a different calculation's limitation.
    if explicit and any(r['lifecycle'] == 'CURRENT' and r['payload']['kind'] == 'CALCULATION'
                        and r['payload']['slot'] == slot and r['payload']['calculation']['status'] == 'VALID'
                        for r in packet['records']):
        return None
    focus = workset['node_scope']
    accepted = {r['node_id']: r for r in trace['children']}
    for child in focus['input'].get('children', ()):
        leaf = child['node_id']
        if leaf not in leaves or child['status'] != 'LIMITED' or child['evidence_refs'] or leaf not in accepted:
            continue
        own = [r for r in materials[leaf] if r['mandatory'] and r['company_id'] == unit.company_id]
        absent = any(r['kind'] == 'CALCULATION' and r['calculation_limits'] == ['MISSING_INPUT']
                     and any(needs[n]['calculation_slot'] == slot for n in r['need_ids']) for r in own)
        if not (absent if explicit else any(r['kind'] in {'TEXT_EVIDENCE', 'REPORTED_AMOUNT', 'METRIC'} for r in own)):
            continue
        for qid in unit.qualifier_ids:
            q = qualifiers[qid]
            if (q['company_ids'] == [unit.company_id] and q['item_ids'] == [unit.item_id]
                    and q['requirement']['detail'] in accepted[leaf]['limitations']):
                reason = 'ADOPTED_MISSING_CALCULATION_INPUT' if explicit else 'TEMPLATE_CALCULATION_OUTSIDE_ADOPTED_SCOPE'
                return reason, CalculationLimitation(item_id=unit.item_id, qualifier_id=qid,
                    node_proof_sha256=accepted[leaf]['validation_sha256'])
    return None


def assess_fulfillment(binding, units, claims, records, relations, commit, context, stop, qualifiers):
    """Project current outcomes after C4 provenance checks, never infer adoption.

    units/catalog/qualifiers are the deterministic C5 views of that same commit.
    A program limited-boundary is per facet and bound to the exact stop context;
    without P3's actual route proof an unfulfilled facet remains MISSING.
    """
    binding = AnalysisRequirementBinding.model_validate(binding)
    compiled = binding.compiled
    company, revision = binding.company_id, stop['research_revision']
    commit_id = commit['result']['operation_id']
    acceptance_sha = stable_sha256(commit['accepted_analysis'])
    requirements_sha = stable_sha256(compiled.model_dump(mode='json'))
    own_units = {u.item_id: u for u in units if u.company_id == company}
    failed_ratios = {i: noncomparable_reads(u, records, context) for i, u in own_units.items()}
    items = {i.item_id: i for i in compiled.items}
    if (set(own_units) != set(items) or len(own_units) != sum(u.company_id == company for u in units)
            or revision < commit['result']['revision']
            or any(u.accepted_commit_id != commit_id or u.parent_requirement_id != items[i].parent_requirement_id
                   for i, u in own_units.items())
            or context.get('requirements_binding') != binding.model_dump(mode='json')):
        raise ValueError('Fulfillment views do not belong to the exact accepted requirements')
    stop_context = {k: v for k, v in stop.items() if k != 'requirement_boundaries'}
    boundaries = [ProgramLimitedBoundary.model_validate(v) for v in stop.get('requirement_boundaries', ())]
    boundary_keys = [(b.company_id, b.item_id, b.facet_id) for b in boundaries]
    if len(set(boundary_keys)) != len(boundary_keys):
        raise ValueError('Duplicate program limited boundary')
    applicable = {(c, i['item_id']) for i in context['canonical_packet']['spec']['answer_items']
                  for c in i['company_ids']}
    if any((b.company_id, b.item_id) not in applicable for b in boundaries):
        raise ValueError('Program limited boundary is outside the frozen item/facet scope')
    rules = compiled.completion_rules
    requirements = {r['item_id']: r for r in context['registry']['requirements']}
    for boundary in (b for b in boundaries if b.company_id == company):
        if (boundary.item_id not in items
                or boundary.facet_id not in {f['facet_id'] for f in requirements[boundary.item_id]['facets']}):
            raise ValueError('Program limited boundary is outside the frozen item/facet scope')
        if (stop.get('status') != 'LIMITED_READY_FOR_WRITER'
                or boundary.stop_reason not in rules.limited_stop_reasons
                or boundary.stop_reason != stop.get('stop_reason') or boundary.input_revision != revision
                or boundary.source_lock_sha256 != binding.source_lock_sha256
                or boundary.requirements_sha256 != requirements_sha or boundary.accepted_commit_id != commit_id
                or boundary.acceptance_sha256 != acceptance_sha
                or boundary.stop_context_sha256 != stable_sha256(stop_context)):
            raise ValueError('Program limited boundary is not the current accepted stop proof')
    outcomes = []
    from finresearch.workflow.analysis.context_company_roots import COMPLETION
    # The original C4 replayer and the company CAS verify this map against the
    # same receipt. It names only FACT facets absent from a verified root.
    completed = next((row['limited_facets'] for row in commit['accepted_analysis']['normalization_map']
                      if row.get('kind') == COMPLETION), {})

    def make(kind, parent, item, mandatory, identifier, disposition, *, reason=None, **extra):
        return ScopedFulfillment(obligation_id=identifier, company_id=company,
            parent_requirement_id=parent, item_id=item, kind=kind, mandatory=mandatory,
            requirements_sha256=requirements_sha, input_revision=revision, disposition=disposition,
            accepted_commit_ids=(commit_id,), reason=reason, **extra)

    def calculate(definition, owner):
        parent, item = owner.parent_requirement_id, owner.item_id
        eligible = {h: c for h, c in claims.items() if c['company_id'] == company
                    and c['item_id'] in items and items[c['item_id']].parent_requirement_id == parent
                    and (item is None or c['item_id'] == item)}
        roots, valid, unusable, matched, values, statuses = [], [], [], [], set(), set()
        invalid, missing_ancestry = None, False
        for handle, claim in sorted(eligible.items()):
            try:
                reached = accepted_closure((claim['claim_ref'],), records, relations)
            except ValueError as exc:
                invalid = str(exc)
                continue
            # Carry only the limitation, never a number. The same period, unit,
            # formula and input checks below apply to both sources.
            reached.update(failed_ratios[claim['item_id']])
            for record in reached.values():
                payload = record['payload']
                if payload['kind'] != 'CALCULATION' or payload['slot'] != definition.calculation_slot:
                    continue
                c = payload['calculation']
                if (c['company_id'] != company or c['comparison_period'] != list(definition.period)
                        or c['formula_id'] != definition.formula_id or c['formula_version'] != definition.formula_version
                        or c['output_unit'] != definition.output_unit or c['currency'] != 'CNY'
                        or c['statement_scope'] != 'CONSOLIDATED'):
                    invalid = 'NUMBER_CONTEXT_MISMATCH'
                    continue
                roots.append(claim['claim_ref'])
                statuses.add(c['status'])
                if c['status'] == 'VALID' and c['value'] is not None:
                    valid.append(record['ref']); matched.append(handle); values.add(Decimal(str(c['value'])))
                elif c['status'] != 'VALID' and c['value'] is None:
                    if c['status'] in rules.noncomparable_statuses and missing_calculation_inputs(record['ref'], records):
                        missing_ancestry = True
                    else:
                        unusable.append(record['ref'])
                else:
                    invalid = 'CALCULATION_STATUS_VALUE_MISMATCH'
        if len(values) > 1 or len(statuses) > 1:
            invalid = 'CONTRADICTORY_NUMBER_MAPPING'
        scoped_units = [u for i, u in own_units.items() if items[i].parent_requirement_id == parent
                        and (item is None or i == item)]
        limited = bool(scoped_units) and all(u.status == 'LIMITED' and u.explanation.strip()
                                           and u.qualifier_ids for u in scoped_units)
        if invalid:
            disposition, reason = 'INVALID', invalid
        elif missing_ancestry:
            disposition, reason = 'MISSING', 'MISSING_INPUT_IS_NOT_NONCOMPARABLE'
        elif valid:
            disposition, reason = 'SATISFIED', None
        elif unusable and statuses <= set(rules.noncomparable_statuses) and limited:
            disposition, reason = 'EXPLICIT_NONCOMPARABLE', 'REGISTERED_' + next(iter(statuses))
        else:
            limitations = (None if statuses - {'MISSING_INPUT'} else
                _calculation_limitations(definition, scoped_units, commit, context, stop, qualifiers))
            if limitations:
                reason, proof = limitations
                return make('CALCULATION', parent, item, owner.mandatory, definition.obligation_id,
                    'ALLOWED_LIMITED', reason=reason, calculation_slot=definition.calculation_slot,
                    calculation_limitations=(proof,))
            disposition, reason = 'MISSING', ('MISSING_INPUT_IS_NOT_NONCOMPARABLE' if 'MISSING_INPUT' in statuses
                else 'NO_ACCEPTED_LIMITED_EXPLANATION' if unusable else 'REQUIRED_NUMBER_NOT_ADOPTED')
        return make('CALCULATION', parent, item, owner.mandatory, definition.obligation_id, disposition,
            reason=reason, calculation_slot=definition.calculation_slot, finding_refs=_refs(roots),
            calculation_refs=_refs(valid), unusable_calculation_refs=_refs(unusable),
            allowed_claim_handles=sorted(set(matched)), number_slot_ids=[number_slot_id(r) for r in _refs(valid)])

    for definition in compiled.calculations:
        outcomes.extend(calculate(definition, owner) for owner in definition.bindings)

    def limited_gap(unit, facet):
        candidates = [b for b in boundaries if (b.company_id, b.item_id, b.facet_id) == (company, unit.item_id, facet)]
        if not candidates:
            return []
        boundary = candidates[0]
        if unit.status != 'LIMITED' or not unit.explanation.strip() or not unit.qualifier_ids:
            return []
        gap = records.get(ref_key(boundary.gap_ref))
        if (gap is None or gap['lifecycle'] != 'CURRENT' or gap['validation'] == 'REJECTED'
                or gap['payload']['kind'] != 'GAP' or gap['payload']['status'] != 'LIMITED'
                or gap['payload']['company_id'] != company
                or unit.parent_requirement_id not in gap['payload']['answer_requirement_ids']):
            return []
        for qid in unit.qualifier_ids:
            q = qualifiers[qid]
            if (unit.item_id in q['item_ids'] and company in q['company_ids']
                    and boundary.gap_ref.model_dump(mode='json') in q['requirement'].get('refs', ())):
                return [boundary.gap_ref]
        return []

    for item_id, item in sorted(items.items()):
        unit, requirement = own_units[item_id], requirements[item_id]
        from finresearch.workflow.evidence.context_activation import accepted_item_policy
        activation = accepted_item_policy(context['projection'],
            commit['accepted_analysis']['context_acceptance']['adoption_report'], company, item_id)
        active = context['projection']['activated'].get(company + ':' + item_id, ())
        if activation is not None:
            active = activation['required']
        availability = acquisition_view(context['canonical_packet'], requirement,
            registry=context['registry'], active_facets=active)
        expected = {f['facet_id'] for f in requirement['facets'] if f['mandatory'] or f['facet_id'] in active}
        actual = {f['facet_id']: f for f in unit.facet_requirements
                  if (f.get('required_for_full_answer', False) if activation is not None else f['active'])}
        if activation is not None and any(f.get('activation_state') != activation['states'].get(f['facet_id'])
                or f['active'] != (f['facet_id'] in activation['active']) for f in unit.facet_requirements):
            raise ValueError('Fulfillment activation differs from the accepted current predicate result')
        if set(actual) != expected:
            raise ValueError('Fulfillment facets differ from the frozen active requirements')
        root = context.get('verified_limited_item_roots', {}).get(item_id)
        limited_root = (root if root and stop.get('status') == 'LIMITED_READY_FOR_WRITER'
            and unit.status == 'LIMITED' and not (unit.finding_refs or unit.claim_handles or unit.finding_boundaries)
            and any(q['company_ids'] == [company] and q['item_ids'] == [item_id]
                and not q['applies_to_refs'] and q['requirement']['detail'] == root['detail']
                for key in unit.qualifier_ids for q in (qualifiers[key],)) else None)
        item_outcomes = []
        for facet in sorted(expected):
            adopted, acquired = actual[facet]['adopted_status'], availability['facet_status'][facet]
            gaps = []
            missing_detail = completed.get(item_id, {}).get(facet)
            root_limited = (missing_detail and unit.status == 'LIMITED' and unit.finding_refs
                and stop.get('status') == 'LIMITED_READY_FOR_WRITER'
                and any(q['company_ids'] == [company] and q['item_ids'] == [item_id]
                    and q['requirement']['reason_code'] == 'MISSING_EVIDENCE'
                    and q['requirement']['detail'] == missing_detail
                    for key in unit.qualifier_ids for q in (qualifiers[key],)))
            if unit.status not in {'ANSWERED', 'LIMITED'}:
                disposition, reason = 'INVALID', 'ITEM_NOT_CURRENTLY_ACCEPTED_FOR_WRITING'
            elif adopted == 'COVERED' and acquired != 'COVERED':
                disposition, reason = 'INVALID', 'ADOPTION_CURRENT_MATERIAL_MISMATCH'
            elif adopted == 'COVERED':
                disposition, reason = 'SATISFIED', None
            elif limited_root:
                disposition, reason = 'ALLOWED_LIMITED', limited_root['reason']
            elif root_limited:
                disposition, reason = 'ALLOWED_LIMITED', 'FACT_NOT_ADOPTED_BY_VERIFIED_ROOT'
            elif acquired == 'COVERED':
                spec = next(f for f in requirement['facets'] if f['facet_id'] == facet)
                if _cited_table_values(unit, spec, context, records, relations):
                    disposition, reason = 'ALLOWED_LIMITED', TABLE_VALUES_ONLY
                else:
                    disposition, reason = 'MISSING', 'ACQUIRED_BUT_NOT_ADOPTED'
            elif (gaps := limited_gap(unit, facet)):
                disposition, reason = 'ALLOWED_LIMITED', 'ACCEPTED_LIMITED_GAP_AND_PROGRAM_STOP'
            else:
                disposition, reason = 'MISSING', 'NO_AUTHORIZED_LIMITED_COMPLETION'
            identity = 'facet-' + stable_sha256({'requirements': requirements_sha, 'item': item_id, 'facet': facet})[:24]
            outcome = make('EVIDENCE_FACET', item.parent_requirement_id, item_id, item.mandatory, identity,
                disposition, reason=reason, facet_id=facet, finding_refs=unit.finding_refs, limitation_refs=gaps,
                limited_root_proof_sha256=limited_root['proof_sha256']
                if limited_root and disposition == 'ALLOWED_LIMITED' else None)
            item_outcomes.append(outcome); outcomes.append(outcome)
        try:
            reached = accepted_closure(unit.finding_refs, records, relations)
            bound = {ref_key(b['finding_ref']) for b in unit.finding_boundaries}
            valid = (unit.status in {'ANSWERED', 'LIMITED'} and bool(unit.finding_refs)
                     and bound == {ref_key(r) for r in unit.finding_refs}
                     and all(b['known_facts'] == [reached[ref_key(b['finding_ref'])]['payload']['statement']]
                             and b['assertion_ceiling'] == item.assertion_ceiling for b in unit.finding_boundaries))
            limited = limited_root or (unit.status == 'LIMITED' and item_outcomes
                       and all(o.disposition == 'ALLOWED_LIMITED' for o in item_outcomes))
            disposition = ('INVALID' if unit.status not in {'ANSWERED', 'LIMITED'} else
                           'SATISFIED' if valid else 'ALLOWED_LIMITED' if limited else 'MISSING')
            reason = (None if valid else 'ITEM_NOT_CURRENTLY_ACCEPTED_FOR_WRITING'
                      if disposition == 'INVALID' else limited_root['reason'] if limited_root
                      else 'ACCEPTED_LIMITED_BOUNDARY' if limited
                      else 'ACCEPTED_ASSERTION_BOUNDARY_MISSING')
        except (ValueError, KeyError):
            disposition, reason = 'INVALID', 'ASSERTION_CLOSURE_INVALID'
        outcomes.append(make('ASSERTION_BOUNDARY', item.parent_requirement_id, item_id, item.mandatory,
            'assertion-' + stable_sha256({'requirements': requirements_sha, 'item': item_id})[:24],
            disposition, reason=reason, finding_refs=unit.finding_refs,
            limitation_refs=() if limited_root else _refs([r for o in item_outcomes for r in o.limitation_refs]),
            limited_root_proof_sha256=limited_root['proof_sha256'] if limited_root else None))
    parents = {}
    evaluations = {e['requirement_id']: e['status'] for e in commit['evaluations']['requirement_evaluations']}
    for resolution in compiled.parent_resolutions:
        key = resolution.requirement_id
        statuses = {o.disposition for o in outcomes if o.parent_requirement_id == key and o.mandatory}
        units_here = [u for i, u in own_units.items() if items[i].parent_requirement_id == key and items[i].mandatory]
        parents[key] = ('INVALID' if 'INVALID' in statuses else 'OPEN' if 'MISSING' in statuses
            or any(u.status not in {'ANSWERED', 'LIMITED'} for u in units_here) or evaluations[key] == 'OPEN'
            else 'LIMITED' if statuses & {'ALLOWED_LIMITED', 'EXPLICIT_NONCOMPARABLE'}
            or any(u.status == 'LIMITED' for u in units_here) or evaluations[key] == 'LIMITED' else 'MET')
    return RequirementFulfillmentReport(company_id=company, run_sha256=binding.run_sha256,
        requirements_sha256=requirements_sha, input_revision=revision, accepted_commit_id=commit_id,
        acceptance_sha256=acceptance_sha, stop_sha256=stable_sha256(stop), outcomes=outcomes,
        parent_statuses=parents, author_ready=all(o.disposition in READY for o in outcomes if o.mandatory)
            and not any(s in {'OPEN', 'INVALID'} for s in parents.values()))
