"""C4 actual finding/range checks; only the original store can commit results."""
import re
from finresearch.contracts.context_quality_v2 import QuestionEvidenceRequirement, EvidenceUse
from finresearch.contracts.context_analysis import (FindingBoundary, AttributedFindingBoundary,
    ObservationFindingBoundary, parse_finding_boundary)
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import references
from finresearch.workflow.evidence.context_evidence import (records_by_ref, ref_key, assess_use, _slice, _cells,
                               _required, _registry, quote_ranges)
from finresearch.workflow.projection.context_projection import validate_projection, reconstruct_slice

FACT_ADOPTION = 'context-fact-adoption-1'


def _region_key(region):
    value = region.model_dump(mode='json') if hasattr(region, 'model_dump') else region
    return ref_key(value['source_ref']), value['locator_index'], value['start'], value['end']


def candidate_view(packet, response):
    view = {key: value['payload'] for key, value in records_by_ref(packet).items()}
    for mutation in response['proposal']['mutations']:
        operation = mutation['operation']
        if operation == 'CREATE':
            payload = mutation['payload']
            key = (mutation['local_id'], 1, payload['kind'])
            if key in view:
                raise ValueError('Duplicate local candidate finding')
            view[key] = payload
        elif operation in {'REVISE', 'WITHDRAW'}:
            key = ref_key(mutation['target'])
            view.pop(key, None)
            if operation == 'REVISE':
                payload = mutation['payload']
                view[(key[0], key[1] + 1, payload['kind'])] = payload
    return view


def closure(view, refs):
    result, pending = {}, list(refs)
    while pending:
        ref = pending.pop()
        key = ref_key(ref)
        if key in result:
            continue
        payload = view.get(key)
        if payload is None:
            raise ValueError('Finding closure has unknown, stale or withdrawn dependency')
        result[key] = payload
        pending.extend(references(payload))
    return result


def validate_adoption(packet, projection, requirements, response, evidence_uses, *, registry=None,
                      finding_boundaries=None):
    return _validate_adoption(packet, projection, requirements, response, evidence_uses,
        registry=registry, finding_boundaries=finding_boundaries)


def validate_item_adoption(packet, projection, requirements, response, evidence_uses, item_keys, *, registry=None,
                           finding_boundaries=None):
    """Original per-item rules over the full frozen C3; no global acceptance."""
    if finding_boundaries is None:
        raise ValueError('Scoped adoption requires explicit actual finding boundaries')
    item_keys = tuple(tuple(k) for k in item_keys)
    report = _validate_adoption(packet, projection, requirements, response, evidence_uses,
        registry=registry, finding_boundaries=finding_boundaries, item_scope=item_keys)
    accepted = report.pop('accepted')
    report['authority'] = 'SCOPED_STRUCTURAL_ADOPTION_NOT_COMPLETE_C4'
    return {'contract_revision': 'scoped_item_adoption_1', 'item_keys': item_keys,
        'scope_accepted': accepted, 'checks': report, 'full_response_accepted': False,
        'execution_allowed': False, 'reuse_authorized': False,
        'not_checked': ['GLOBAL_ITEM_COVERAGE', 'PARENT_SUFFICIENCY', 'GLOBAL_STOP_DECISION',
                        'FULL_BUSINESS_CONTRACT_AND_CAS', 'SEMANTICS', 'BINDING_FRESHNESS_FOR_REUSE']}


def _validate_adoption(packet, projection, requirements, response, evidence_uses, *, registry=None,
                       finding_boundaries=None, item_scope=None):
    validate_projection(projection, packet, requirements, registry=registry)
    if projection['status'] != 'READY':
        raise ValueError('CONTEXT_INSUFFICIENT is not an actual delivery')
    from finresearch.contracts.context_choices import PURPOSE_POLICY
    policy = projection['requested_schema'].get('x-adoption-policy')
    if policy not in {None, PURPOSE_POLICY}:
        raise ValueError('Unknown frozen adoption policy')
    purpose_policy = policy == PURPOSE_POLICY
    requirements = tuple(QuestionEvidenceRequirement.model_validate(r) for r in requirements)
    uses = tuple(EvidenceUse.model_validate(u) for u in evidence_uses)
    view = candidate_view(packet, response)
    evaluations = {(e['company_id'], e['item_id']): e for e in response['answer_item_evaluations']}
    expected = {(r.company_id, r.item_id) for r in requirements}
    if item_scope is not None:
        if not item_scope or len(set(item_scope)) != len(item_scope) or not set(item_scope) <= expected:
            raise ValueError('Scoped adoption requires unique actual original item keys')
        expected = set(item_scope)
        requirements = tuple(r for r in requirements if (r.company_id, r.item_id) in expected)
        if (response.get('requirement_evaluations') or response['proposal'].get('stop_reason') is not None
                or response.get('need_evaluations')):
            raise ValueError('Scoped adoption cannot impersonate parent, stop or need decisions')
    if len(evaluations) != len(response['answer_item_evaluations']) or set(evaluations) != expected:
        raise ValueError('Actual item evaluations missing, duplicated or outside requirements')
    from finresearch.workflow.evidence.context_activation import accept_activation, item_scope_activation
    activation = (accept_activation(projection, packet, registry, response) if item_scope is None else
                  item_scope_activation(projection, packet, registry, response, item_scope))
    from .context_evidence import node_read_registry
    extended = node_read_registry(packet, registry)
    if extended is not registry:
        registry = extended
        requirements = tuple(r for r in registry.requirements if (r.company_id, r.item_id) in expected)
    units = {q['quote_id']: q for q in packet['quote_units']}
    sources_by_ref = records_by_ref(packet)
    delivered = set(projection['manifest']['anchor_quote_ids'])
    slices = {}
    for identifier, value in projection['payload']['source_slices'].items():
        actual = _slice(packet, value['origin'])
        if actual.text != reconstruct_slice(projection, identifier):
            raise ValueError('SourceSlice no longer matches canonical source')
        slices[identifier] = actual
    catalog = projection['payload'].get('fact_catalog')
    errors, checks, adopted, seen_uses, use_checks = [], [], {}, set(), []
    boundaries = None if finding_boundaries is None else tuple(parse_finding_boundary(b) for b in finding_boundaries)
    expected_bounds, observed_bounds = set(), set()
    for requirement in requirements:
        key = (requirement.company_id, requirement.item_id)
        evaluation = evaluations[key]
        reached = closure(view, evaluation['finding_refs'])
        slots = {p['slot'] for p in reached.values() if p['kind'] == 'CALCULATION'
                 and p['calculation']['status'] == 'VALID'
                 and p['calculation']['company_id'] == requirement.company_id}
        item_key = requirement.company_id + ':' + requirement.item_id
        active = set(activation['required_for_full_answer'].get(item_key, ())) if activation is not None else set(
            projection['activated'].get(item_key, ()))
        required = {f.facet_id for f in requirement.facets if f.mandatory or f.facet_id in active}
        facets = {f.facet_id: f for f in requirement.facets
                  if activation is not None or f.facet_id in required}
        permitted = set(facets) if activation is not None else None
        selected, selected_slices, per_facet = set(), {}, {f: (set(), {}) for f in facets}
        expected_bounds.update((requirement.company_id, requirement.item_id, ref_key(r)) for r in evaluation['finding_refs'])
        for use in uses:
            if (use.company_id, use.item_id) != key:
                continue
            finding_key = ref_key(use.finding_ref)
            signature = (use.company_id, use.item_id, finding_key, use.facet_ids, use.quote_ids, use.source_slice_ids)
            if signature in seen_uses:
                errors.append(requirement.item_id + ': duplicate evidence use')
            seen_uses.add(signature)
            if len(set(use.quote_ids)) != len(use.quote_ids) or len(set(use.source_slice_ids)) != len(use.source_slice_ids):
                errors.append(requirement.item_id + ': duplicate evidence identifier in use')
            if finding_key not in {ref_key(r) for r in evaluation['finding_refs']}:
                errors.append(requirement.item_id + ': adoption not bound to this item finding')
                continue
            if (not use.facet_ids or len(set(use.facet_ids)) != len(use.facet_ids)
                    or not set(use.facet_ids) <= set(facets)):
                errors.append(requirement.item_id + ': unknown, inactive or duplicate evidence facet')
                continue
            reviews = [r for r in evaluation.get('finding_reviews', ()) if ref_key(r['finding_ref']) == finding_key]
            if reviews and (not purpose_policy or view[finding_key]['kind'] != 'JUDGMENT') and any(r['contribution'] != use.role for r in reviews):
                errors.append(requirement.item_id + ': adoption role differs from finding review')
            if any(facets[f].scope_kind == 'COUNTEREVIDENCE' for f in use.facet_ids) and use.role not in {'WEAKEN', 'CONTRADICT', 'CONTEXT'}:
                errors.append(requirement.item_id + ': counterevidence cannot be relabeled as support')
            finding_closure = closure(view, (use.finding_ref,))
            valid_quotes, valid_slices = set(), {}
            scope_facts_by_region = {}
            for identifier in use.quote_ids:
                if identifier not in delivered:
                    errors.append(requirement.item_id + ': adopted quote was not delivered')
                    continue
                unit = units[identifier]
                years = {sources_by_ref[ref_key(r)]['payload']['fiscal_year'] for r in unit['source_refs']}
                # A page ref alone is not evidence that a particular range was used.
                prefixes = {'COMPANY': '公司披露：', 'AUDITOR': '审计师报告：', 'UNKNOWN': '原文摘录（主体未明确）：'}
                statement = prefixes[unit['issuer']] + unit['raw_quote']
                matches = {k for k, p in finding_closure.items() if p['kind'] == 'PHENOMENON' and p.get('phenomenon_type') == 'DISCLOSURE'
                           and p['statement'] == statement
                           and p['company_id'] == requirement.company_id and years == {p.get('fiscal_year')}
                           and {ref_key(r) for r in unit['source_refs']} <= {ref_key(r) for r in p['dependencies']}
                           }
                if not matches:
                    errors.append(requirement.item_id + ': quote range is not used by the actual finding')
                    continue
                valid_quotes.add(identifier)
                for region in quote_ranges(packet, unit):
                    scope_facts_by_region.setdefault(_region_key(region), set()).update(matches)
            for identifier in use.source_slice_ids:
                source = slices.get(identifier)
                if source is None:
                    errors.append(requirement.item_id + ': adopted source slice was not delivered')
                    continue
                from finresearch.workflow.evidence.evidence_units import issuer_prefix
                matches = {k for k, p in finding_closure.items() if p['kind'] == 'PHENOMENON' and p.get('phenomenon_type') == 'DISCLOSURE'
                        and p['statement'] == issuer_prefix(source.issuer) + source.text
                        and ref_key(source.origin.source_ref) in {ref_key(r) for r in p['dependencies']}
                        and p['company_id'] == source.company_id and p['fiscal_year'] == source.fiscal_year
                        }
                if not matches:
                    errors.append(requirement.item_id + ': source slice is not used by the actual finding')
                    continue
                valid_slices[identifier] = source
                scope_facts_by_region.setdefault(_region_key(source.origin), set()).update(matches)
            if not use.quote_ids and not use.source_slice_ids:
                errors.append(requirement.item_id + ': empty evidence use')
            selected.update(valid_quotes)
            selected_slices.update(valid_slices)
            actual_cells = {}
            source_refs = set()
            for identifier in valid_quotes:
                for region in quote_ranges(packet, units[identifier]):
                    actual_cells.update(_cells(_slice(packet, region)))
                    source_refs.add(ref_key(region.source_ref))
            for source in valid_slices.values():
                actual_cells.update(_cells(source))
                source_refs.add(ref_key(source.origin.source_ref))
            if view[finding_key]['kind'] == 'JUDGMENT' and (purpose_policy or use.role in {'SUPPORT', 'WEAKEN', 'CONTRADICT'}):
                relations = [*packet.get('relations', ()), *response['proposal'].get('relations', ())]
                all_scope_facts = set().union(*scope_facts_by_region.values()) if scope_facts_by_region else set()
                scoped_finding = any(ref_key(r['judgment_ref']) == finding_key and r.get('source_fact_ref') is not None
                                     for r in relations)
                if not any(ref_key(r['judgment_ref']) == finding_key and ref_key(r['source_ref']) in source_refs
                           and r['relation'] == use.role and ((r.get('source_fact_ref') is None and not scoped_finding)
                               or r.get('source_fact_ref') is not None and ref_key(r['source_fact_ref']) in all_scope_facts)
                           for r in relations):
                    errors.append(requirement.item_id + ': adoption role has no matching actual relation')
                if catalog is not None:
                    regions = [region for identifier in valid_quotes
                               for region in quote_ranges(packet, units[identifier])]
                    regions.extend(source.origin for source in valid_slices.values())
                    for region in regions:
                        if not any(ref_key(r['judgment_ref']) == finding_key
                                and ref_key(r['source_ref']) == ref_key(region.source_ref)
                                and r['relation'] == use.role
                                and (not r.get('locator_indexes') or region.locator_index in r['locator_indexes'])
                                and ((r.get('source_fact_ref') is None and not scoped_finding)
                                    or r.get('source_fact_ref') is not None and ref_key(r['source_fact_ref'])
                                    in scope_facts_by_region.get(_region_key(region), set()))
                                for r in relations):
                            errors.append(requirement.item_id + ': adoption role lacks a relation for each actual source range')
            if purpose_policy and view[finding_key]['kind'] == 'JUDGMENT':
                # Every selected range has exactly one actual role, including
                # CONTEXT. An overall finding review cannot overwrite it.
                for region_key, fact_keys in scope_facts_by_region.items():
                    matching = {r['relation'] for r in relations
                        if ref_key(r['judgment_ref']) == finding_key
                        and ref_key(r['source_ref']) == region_key[0]
                        and (not r.get('locator_indexes') or region_key[1] in r['locator_indexes'])
                        and ((r.get('source_fact_ref') is None and not scoped_finding)
                             or r.get('source_fact_ref') is not None and ref_key(r['source_fact_ref']) in fact_keys)}
                    if matching != {use.role}:
                        errors.append(requirement.item_id + ': adoption role is missing or ambiguous for actual source range')
                actual_roles = {r['relation'] for r in relations
                    if ref_key(r['judgment_ref']) == finding_key
                    and ref_key(r['source_ref']) in finding_closure}
                for review in reviews:
                    if review['contribution'] in {'SUPPORT', 'WEAKEN', 'CONTRADICT'} and review['contribution'] not in actual_roles:
                        errors.append(requirement.item_id + ': finding review has no matching actual relation')
            contributions = None
            if catalog is not None:
                declared = catalog['items'][requirement.company_id + ':' + requirement.item_id]['facets']
                candidates = {f: {h for a in declared[f]['alternatives'] for h in a['source_handles']}
                              for f in use.facet_ids}
                handles = sorted(['QUOTE:' + q for q in valid_quotes] +
                                 ['SOURCE_SLICE:' + s for s in valid_slices])
                contributions = {h: sorted(f for f in use.facet_ids if h in candidates[f]) for h in handles}
                if any(not fs for fs in contributions.values()):
                    errors.append(requirement.item_id + ': adopted source has no actual contribution to any declared facet')
                use_checks.append({'company_id': use.company_id, 'item_id': use.item_id,
                    # Immutable audit key in the accepted-response namespace;
                    # C5 must not rewrite this hashed report as a graph edge.
                    'finding_namespace': 'ACCEPTED_RESPONSE', 'finding_key': list(finding_key), 'role': use.role,
                    'source_contributions': contributions})
            for facet in use.facet_ids:
                if not any(any(actual_cells.get(p) == char for p, char in
                        _required(packet, group, _registry(registry)).items())
                        for group in facets[facet].alternatives):
                    errors.append(requirement.item_id + ': declared facet has no actual range contribution')
                per_facet[facet][0].update(q for q in valid_quotes if contributions is None
                    or facet in contributions['QUOTE:' + q])
                per_facet[facet][1].update((s, value) for s, value in valid_slices.items() if contributions is None
                    or facet in contributions['SOURCE_SLICE:' + s])
        report = assess_use(packet, requirement, sorted(selected), slots, registry=registry,
            active_facets=active, source_slices=tuple(selected_slices.values()), permitted_facets=permitted)
        # Merely listing a facet must not let another facet's sources fill it.
        # Keep the frozen requirement intact; assess only each declared facet's uses.
        facet_reports = {}
        for facet, (quote_ids, facet_slices) in per_facet.items():
            assessment = assess_use(packet, requirement, sorted(quote_ids), slots, registry=registry,
                active_facets=active | {facet} if activation is not None else active,
                source_slices=tuple(facet_slices.values()), permitted_facets=permitted)
            facet_reports[facet] = assessment['facet_status'][facet]
        report['adopted_facet_status'] = facet_reports
        if any(facet_reports[f] != 'COVERED' for f in required):
            report['structural_coverage'] = False
            report['completeness']['structural_coverage'] = False
        if activation is not None:
            report['required_for_full_answer_facets'] = sorted(required)
            report['missing_facets'] = sorted(f for f in required if facet_reports[f] == 'MISSING')
            report['unknown_facets'] = sorted(f for f in required if facet_reports[f] == 'UNKNOWN')
            for field, kind in [('table_context', 'TABLE_CONTEXT'), ('note_closure', 'CLOSED_NOTE')]:
                states = [facet_reports[f] for f in required if facets[f].scope_kind == kind]
                report['completeness'][field] = ('NOT_APPLICABLE' if not states else 'UNKNOWN' if 'UNKNOWN' in states
                                                else 'MISSING' if 'MISSING' in states else 'COVERED')
        checks.append(report)
        adopted[requirement.company_id + ':' + requirement.item_id] = {
            'quote_ids': sorted(selected), 'source_slice_ids': sorted(selected_slices)}
        if evaluation['status'] == 'ANSWERED' and not report['structural_coverage']:
            errors.append(requirement.item_id + ': complete answer lacks confirmed range/calculation coverage')
    if any((u.company_id, u.item_id) not in expected for u in uses):
        errors.append('Adoption references unknown item')
    if boundaries is not None:
        reqs = {(r.company_id, r.item_id): r for r in requirements}
        for boundary in boundaries:
            key = boundary.company_id, boundary.item_id, ref_key(boundary.finding_ref)
            if key in observed_bounds or key not in expected_bounds:
                errors.append('Finding boundary duplicated or outside actual item findings')
                continue
            observed_bounds.add(key)
            requirement = reqs[(boundary.company_id, boundary.item_id)]
            if boundary.assertion_ceiling != requirement.assertion_ceiling:
                errors.append(boundary.item_id + ': assertion ceiling differs from frozen requirement')
            if any(not s.strip() for s in (*boundary.known_facts, *boundary.unknowns)):
                errors.append(boundary.item_id + ': empty known fact or unknown boundary')
            finding = view[ref_key(boundary.finding_ref)]
            if boundary.known_facts != (finding['statement'],):
                errors.append(boundary.item_id + ': known facts differ from actual finding')
            expected_kind = {'ATTRIBUTED_EXPLANATION': 'COMPANY_EXPLANATION',
                             'MECHANISM_HYPOTHESIS': 'MECHANISM_HYPOTHESIS'}.get(finding.get('claim_class'))
            direct = isinstance(boundary, ObservationFindingBoundary)
            if finding.get('phenomenon_type') == 'NUMERIC':
                expected_kind = 'VERIFIED_OBSERVATION' if direct else 'DETERMINISTIC_CALCULATION'
            if finding.get('phenomenon_type') == 'DISCLOSURE' and finding['statement'].startswith('审计师报告：'):
                expected_kind = 'AUDIT_PROCEDURE'
            attributed = isinstance(boundary, AttributedFindingBoundary)
            if direct:
                from finresearch.workflow.analysis.context_attribution import numeric_source_attribution
                observation = sources_by_ref.get(ref_key(boundary.observation_ref))
                origin = boundary.row_range.source_ref if boundary.row_range else boundary.statement_ref
                source = sources_by_ref.get(ref_key(origin))
                if (not observation or finding.get('phenomenon_type') != 'NUMERIC'
                        or finding['dependencies'] != [boundary.observation_ref.model_dump(mode='json')]
                        or origin.model_dump(mode='json') not in observation['payload']['dependencies']
                        or (boundary.statement_ref and (not source or not source['payload'].get('statement')))
                        or numeric_source_attribution(packet, observation) != boundary.number_source):
                    errors.append(boundary.item_id + ': direct observation source differs from its accepted finding')
            elif attributed:
                from finresearch.workflow.analysis.context_attribution import resolve_attribution, attribution_errors, SCHEMA_KEY, VERSION
                if projection['requested_schema'].get(SCHEMA_KEY) != VERSION:
                    errors.append(boundary.item_id + ': attribution requires its explicit candidate contract')
                expected_attribution = resolve_attribution(packet, projection, response, uses,
                    boundary.model_dump(mode='json'))
                errors.extend(boundary.item_id + ': ' + e for e in
                    attribution_errors(boundary, finding, expected_attribution))
            elif projection['requested_schema'].get('x-finding-attribution-contract'):
                errors.append(boundary.item_id + ': current candidate attribution is missing')
            if not attributed and expected_kind and boundary.fact_kind != expected_kind:
                errors.append(boundary.item_id + ': claim kind exceeds source/claim class')
            if boundary.fact_kind in {'COMPANY_EXPLANATION', 'AUDIT_PROCEDURE', 'MECHANISM_HYPOTHESIS'} and not boundary.unknowns:
                errors.append(boundary.item_id + ': explanation/audit/hypothesis lacks unknown boundary')
            from finresearch.workflow.writing.quality_article_validation import known_risks
            from finresearch.workflow.analysis.analysis_validation import is_qualitative_judgment
            actual_closure = closure(view, (boundary.finding_ref,))
            fields = {p['slot'] for p in actual_closure.values() if p['kind'] == 'CALCULATION'}
            disclosures = [p['statement'] for p in actual_closure.values()
                           if p['kind'] == 'PHENOMENON' and p.get('phenomenon_type') == 'DISCLOSURE']
            if not attributed and boundary.fact_kind == 'AUDIT_PROCEDURE' and not any(s.startswith('审计师报告：') for s in disclosures):
                errors.append(boundary.item_id + ': audit scope lacks actual auditor disclosure')
            if not attributed and boundary.fact_kind == 'COMPANY_EXPLANATION' and not any(s.startswith('公司披露：') for s in disclosures):
                errors.append(boundary.item_id + ': attributed explanation lacks actual company disclosure')
            if boundary.fact_kind == 'DETERMINISTIC_CALCULATION' and not fields:
                errors.append(boundary.item_id + ': calculation kind lacks registered calculation')
            if finding.get('phenomenon_type') == 'DISCLOSURE' and boundary.fact_kind in {'DETERMINISTIC_CALCULATION', 'MECHANISM_HYPOTHESIS'}:
                errors.append(boundary.item_id + ': disclosure cannot be relabeled as calculation or hypothesis')
            item_facts = closure(view, evaluations[(boundary.company_id, boundary.item_id)]['finding_refs'])
            cash_line = '购买商品、接受劳务支付的现金'
            flow_present = any(p['kind'] == 'PHENOMENON' and p.get('phenomenon_type') == 'DISCLOSURE'
                and cash_line in re.sub(r'\s+', '', p['statement']) for p in item_facts.values())
            classes = {finding.get('claim_class', 'DESCRIPTIVE_RELATION')}
            periods = {tuple(p['calculation']['comparison_period']) for p in actual_closure.values()
                       if p['kind'] == 'CALCULATION' and p['slot'] == 'revenue_ocf_growth_gap_pp'}
            if attributed:
                from finresearch.workflow.analysis.context_financial_assertions import (SCHEMA_KEY as FINANCIAL_KEY,
                    VERSION as FINANCIAL, disclosure_texts, financial_type_errors, source_financial_risks)
                if projection['requested_schema'].get(FINANCIAL_KEY) != FINANCIAL:
                    errors.append(boundary.item_id + ': financial assertions require their candidate contract')
                errors.extend(boundary.item_id + ': ' + e for e in
                              financial_type_errors(boundary.attribution, disclosures))
                # Source text remains literal data; only the new assertion and
                # its explicit unknown boundaries are screened against it.
                assertions = ([finding['statement']] if finding['kind'] == 'JUDGMENT' else [])
                for text in [*assertions, *boundary.unknowns]:
                    errors.extend(boundary.item_id + ': ' + e for e in source_financial_risks(
                        text, disclosures, item_sources=disclosure_texts(item_facts.values())))
            for unknown in boundary.unknowns:
                if not is_qualitative_judgment(unknown, boundary.company_id, packet['spec']['scope']['fiscal_years']):
                    errors.append(boundary.item_id + ': unknown boundary contains unbound quantity')
                errors.extend(boundary.item_id + ': ' + e for e in
                              known_risks(unknown, classes, fields, growth_gap_periods=periods))
                # Narrow, source-conditioned known-risk screen. It does not
                # claim to understand arbitrary negation or financial meaning.
                if not attributed and flow_present and re.search(r'(?:未取得|尚未取得|未交付|没有取得)[^，。；！？]*(?:报表实际支付流量|购买商品、接受劳务支付的现金)', unknown):
                    errors.append(boundary.item_id + ': known reported payment flow cannot be declared unacquired')
        if observed_bounds != expected_bounds:
            errors.append('Actual findings lack explicit known/unknown/assertion boundaries')
    parents = {p['requirement_id']: p for p in response.get('requirement_evaluations', ())}
    items = {i['item_id']: i for i in packet['spec']['answer_items'] if packet.get('company_id', '') in i['company_ids']}
    for requirement, check in zip(requirements, checks):
        parent = parents.get(items.get(requirement.item_id, {}).get('parent_requirement_id'))
        if (parent and parent['status'] == 'MET' and items.get(requirement.item_id, {}).get('mandatory', True)
                and not check['structural_coverage']):
            errors.append(requirement.item_id + ': parent MET lacks actual adoption coverage')
    followups = None
    if catalog is not None:
        from finresearch.workflow.analysis.context_generation import FOLLOWUP, assess_followups
        marker = projection['requested_schema'].get('x-followup-policy')
        strict = projection['requested_schema'].get('properties', {}).get('wire_contract', {}).get('const') == 'CONTEXT_ANALYSIS_SELECTION_2'
        if marker is not None or strict:
            if marker != FOLLOWUP:
                raise ValueError('Candidate adoption requires its frozen followup policy')
            followups = assess_followups(packet, projection, requirements, response, checks, view, registry=registry)
            errors.extend(followups['errors'])
    report = {'accepted': not errors, 'errors': sorted(set(errors)), 'item_checks': checks,
            'canonical_packet_sha256': stable_sha256(packet), 'response_sha256': stable_sha256(response),
            'projection_sha256': projection['identity']['projection_sha256'],
            'requirements_sha256': projection['identity']['requirements_sha256'],
            'evidence_uses_sha256': stable_sha256([u.model_dump(mode='json') for u in uses]),
            'finding_boundaries_sha256': stable_sha256([b.model_dump(mode='json') for b in boundaries]) if boundaries is not None else None,
            'adopted_quotes': adopted, 'semantic_certification': False,
            'authority': 'STRUCTURAL_ADOPTION_REQUIRES_BUSINESS_AND_ATOMIC_COMMIT_VALIDATION'}
    if catalog is not None:
        report.update(fact_adoption_contract=FACT_ADOPTION,
                      fact_catalog_sha256=stable_sha256(catalog), finding_use_checks=use_checks)
    if purpose_policy:
        report['adoption_policy'] = policy
    if activation is not None:
        report['activation'] = activation
    if followups is not None:
        report['followups'] = followups
    return report
