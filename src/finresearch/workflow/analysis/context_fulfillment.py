"""Pure, revision-bound outcomes from the verified C4 closure.

The caller replays the original C4 receipts/authority first. This module neither
accepts model permissions nor modifies a rule, graph, cursor, budget or stop.
P3 can reuse the same report before final STOPPED; C5 repeats it afterwards.
"""
from decimal import Decimal

from finresearch.contracts.context_requirements import (
    AnalysisRequirementBinding, ProgramLimitedBoundary, ScopedFulfillment, RequirementFulfillmentReport)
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
        item_outcomes = []
        for facet in sorted(expected):
            adopted, acquired = actual[facet]['adopted_status'], availability['facet_status'][facet]
            gaps = []
            if unit.status not in {'ANSWERED', 'LIMITED'}:
                disposition, reason = 'INVALID', 'ITEM_NOT_CURRENTLY_ACCEPTED_FOR_WRITING'
            elif adopted == 'COVERED' and acquired != 'COVERED':
                disposition, reason = 'INVALID', 'ADOPTION_CURRENT_MATERIAL_MISMATCH'
            elif adopted == 'COVERED':
                disposition, reason = 'SATISFIED', None
            elif acquired == 'COVERED':
                disposition, reason = 'MISSING', 'ACQUIRED_BUT_NOT_ADOPTED'
            elif (gaps := limited_gap(unit, facet)):
                disposition, reason = 'ALLOWED_LIMITED', 'ACCEPTED_LIMITED_GAP_AND_PROGRAM_STOP'
            else:
                disposition, reason = 'MISSING', 'NO_AUTHORIZED_LIMITED_COMPLETION'
            identity = 'facet-' + stable_sha256({'requirements': requirements_sha, 'item': item_id, 'facet': facet})[:24]
            outcome = make('EVIDENCE_FACET', item.parent_requirement_id, item_id, item.mandatory, identity,
                disposition, reason=reason, facet_id=facet, finding_refs=unit.finding_refs, limitation_refs=gaps)
            item_outcomes.append(outcome); outcomes.append(outcome)
        try:
            reached = accepted_closure(unit.finding_refs, records, relations)
            bound = {ref_key(b['finding_ref']) for b in unit.finding_boundaries}
            valid = (unit.status in {'ANSWERED', 'LIMITED'} and bool(unit.finding_refs)
                     and bound == {ref_key(r) for r in unit.finding_refs}
                     and all(b['known_facts'] == [reached[ref_key(b['finding_ref'])]['payload']['statement']]
                             and b['assertion_ceiling'] == item.assertion_ceiling for b in unit.finding_boundaries))
            limited = (unit.status == 'LIMITED' and item_outcomes
                       and all(o.disposition == 'ALLOWED_LIMITED' for o in item_outcomes))
            disposition = ('INVALID' if unit.status not in {'ANSWERED', 'LIMITED'} else
                           'SATISFIED' if valid else 'ALLOWED_LIMITED' if limited else 'MISSING')
            reason = (None if valid else 'ITEM_NOT_CURRENTLY_ACCEPTED_FOR_WRITING'
                      if disposition == 'INVALID' else 'ACCEPTED_LIMITED_BOUNDARY' if limited
                      else 'ACCEPTED_ASSERTION_BOUNDARY_MISSING')
        except (ValueError, KeyError):
            disposition, reason = 'INVALID', 'ASSERTION_CLOSURE_INVALID'
        outcomes.append(make('ASSERTION_BOUNDARY', item.parent_requirement_id, item_id, item.mandatory,
            'assertion-' + stable_sha256({'requirements': requirements_sha, 'item': item_id})[:24],
            disposition, reason=reason, finding_refs=unit.finding_refs,
            limitation_refs=_refs([r for o in item_outcomes for r in o.limitation_refs])))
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
