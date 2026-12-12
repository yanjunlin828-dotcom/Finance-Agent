"""Program stop proofs for exact registered missing ranges, never model permits.

The caller holds the session lock and replays original C4 receipts first. Local
prospective-window verification does not register, deliver or adopt any text.
The same projection is replayed at C5, including published read-only rebuilds.
"""
from decimal import Decimal

from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceRange
from finresearch.contracts.context_requirements import AnalysisRequirementBinding, ProgramLimitedBoundary
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_activation import accepted_item_policy
from finresearch.workflow.evidence.context_evidence import acquisition_view, covers, ref_key, _cells

VERSION = 'context-limited-boundary-1'


def _current_ranges(records):
    return [SourceRange(source_ref=r.ref, document_id=loc.document_id,
        document_sha256=loc.document_sha256, snapshot_id=loc.snapshot_id,
        pdf_page=loc.pdf_page, locator_index=i, start=0, end=len(loc.text))
        for r in records if r.lifecycle == 'CURRENT' and r.validation != 'REJECTED'
        and r.payload.kind == 'EVIDENCE' for i, loc in enumerate(r.payload.locators) if loc.text]


def _window_covers(source, payload):
    """Compare physical characters; do not invent an acquired graph reference."""
    loc = payload['locators'][0]
    origin = source.origin
    if ((payload['company_id'], payload['fiscal_year'], loc['document_published_on'],
            loc['document_id'], loc['document_sha256'], loc['snapshot_id'], loc['pdf_page']) !=
            (source.company_id, source.fiscal_year, source.document_published_on.isoformat(),
             origin.document_id, origin.document_sha256, origin.snapshot_id, origin.pdf_page)):
        return False
    lines = loc['text'].splitlines()
    for (_, line, column), char in _cells(source).items():
        offset = line - loc['line_start']
        if not 0 <= offset < len(lines):
            return False
        text = lines[offset]
        if char == '\n':
            if column != len(text) or offset == len(lines) - 1:
                return False
        elif column >= len(text) or text[column] != char:
            return False
    return True


def _covers_alternative(packet, registry, facet, current_ranges, windows):
    slices = {s.origin.model_dump_json(): s for s in registry.slices}
    return any(all(covers(packet, (region,), current_ranges, registry=registry)
                   or any(_window_covers(slices[region.model_dump_json()], payload) for payload in windows)
                   for region in group) for group in facet.alternatives)


def _actual_stop_route(session, executor, stop, state, needs):
    """Validate the existing stop predicate, without spending or extending it."""
    from finresearch.workflow.orchestration.research_router import ResearchRouter
    control = session.research_control
    limits, reason = control.limits, stop['stop_reason']
    if (state['active'] is not None or state['phase'] not in {'ROUTE', 'STOPPED'}
            or state['expected_revision'] != stop['research_revision']
            or not stop.get('writer_budget_available') or not needs):
        return None
    allowed = {'MODEL_CALL_LIMIT_WRITER_RESERVED', 'COST_LIMIT_WRITER_RESERVED', 'NO_PROGRESS_LIMIT',
               'NO_REGISTERED_EXPANSION', 'NO_ACTIONABLE_REGISTERED_READ', 'USER_REVIEW_STOP_LIMITED'}
    if reason not in allowed:
        return None
    budget = stop['model_budget']
    actual = control.budget.snapshot()
    # A later writer reservation is allowed; research calls cannot change.
    if (actual['total_calls'] < budget['total_calls'] or
            actual['calls_by_probe'].get('offline', 0) != budget['calls_by_probe'].get('offline', 0)):
        raise ValueError('Program limited stop does not match its original research budget')
    plan = session.store.planning().accepted
    router = ResearchRouter(executor)
    request = router.compile(plan, needs, state['attempted'])
    predicates = {
        'MODEL_CALL_LIMIT_WRITER_RESERVED': request['status'] == 'READY'
            and budget['total_calls'] >= limits.maximum_total_model_calls - 1,
        'COST_LIMIT_WRITER_RESERVED': request['status'] == 'READY'
            and Decimal(budget['reserved_cost']) + limits.estimated_cost_per_call + limits.writer_reserved_cost
                > limits.simulated_currency_limit,
        'NO_PROGRESS_LIMIT': state['no_progress_batches'] >= session.runtime.maximum_no_progress_batches,
        'NO_REGISTERED_EXPANSION': request.get('reason') == 'NO_REGISTERED_EXPANSION',
        'NO_ACTIONABLE_REGISTERED_READ': request.get('reason') == 'NO_ACTIONABLE_REGISTERED_READ',
        'USER_REVIEW_STOP_LIMITED': state.get('requested_stop') == 'USER_REVIEW_STOP_LIMITED',
    }
    if not predicates[reason]:
        return None
    return router, request


def project_limited_stop(session, executor, spec, current, commits, contexts, stop, state):
    """Reproducible exact need→gap→facet proof for the real route and resources.

    Only registered EXTEND_EXCERPT ranges have a mechanically provable facet
    association in the present q1 need contract. A text query/parent ID alone
    never grants all missing facets. All other missing obligations remain and
    the shared readiness check blocks them. This function makes no new need.
    """
    base = {k: v for k, v in stop.items() if k not in {'requirement_route', 'requirement_boundaries'}}
    if base['status'] != 'LIMITED_READY_FOR_WRITER':
        return base
    needs = [n for company in spec.scope.companies if company in commits
             for n in commits[company]['evaluations']['proposal']['needs']
             if n['local_id'] not in state.get('suppressed_control_need_ids', ())]
    actual_route = _actual_stop_route(session, executor, base, state, needs)
    if actual_route is None:
        return base
    router, request = actual_route
    from finresearch.workflow.orchestration.material_verification import excerpt
    view = {ref_key(r.ref): r for r in current}
    ranges = _current_ranges(current)
    proofs, scoped = [], []
    for company in spec.scope.companies:
        if company not in commits:
            continue
        commit, context = commits[company], contexts[company]
        binding = AnalysisRequirementBinding.model_validate(context['requirements_binding'])
        if base['stop_reason'] not in binding.compiled.completion_rules.limited_stop_reasons:
            continue
        registry = EvidenceRegistry.model_validate(context['registry'])
        packet = dict(context['canonical_packet'], records=[r.model_dump(mode='json') for r in current])
        items = {i.item_id: i for i in spec.answer_items}
        evaluations = {e['item_id']: e for e in commit['evaluations']['answer_item_evaluations']}
        for requirement in registry.requirements:
            item, evaluation = items[requirement.item_id], evaluations[requirement.item_id]
            if evaluation['status'] != 'LIMITED' or not evaluation['explanation'].strip():
                continue
            activation = accepted_item_policy(context['projection'],
                commit['accepted_analysis']['context_acceptance']['adoption_report'], company, item.item_id)
            required = activation['required'] if activation is not None else set()
            availability = acquisition_view(packet, requirement, registry=registry, active_facets=required)
            for facet in requirement.facets:
                if (not (facet.mandatory or facet.facet_id in required) or not facet.alternatives
                        or facet.boundary_authority == 'UNKNOWN'
                        or availability['facet_status'][facet.facet_id] != 'MISSING'):
                    continue
                selected = None
                for need in sorted(needs, key=lambda n: (n['company_id'], n['local_id'])):
                    if (need['kind'] != 'EXTEND_EXCERPT' or need['company_id'] != company
                            or item.item_id not in need['answer_item_ids']
                            or item.parent_requirement_id not in need['answer_requirement_ids']):
                        continue
                    gaps = [ref for ref in evaluation['gap_refs'] if ref in need['target_refs']
                        and ref_key(ref) in view and view[ref_key(ref)].lifecycle == 'CURRENT'
                        and view[ref_key(ref)].validation != 'REJECTED'
                        and view[ref_key(ref)].payload.kind == 'GAP'
                        and view[ref_key(ref)].payload.status == 'LIMITED'
                        and view[ref_key(ref)].payload.company_id == company
                        and item.parent_requirement_id in view[ref_key(ref)].payload.answer_requirement_ids
                        and any(q['requirement']['reason_code'] == 'MISSING_EVIDENCE'
                            and company in q['company_ids'] and item.item_id in q['item_ids']
                            and ref in q['requirement'].get('refs', ()) for q in commit['qualifiers'])]
                    if not gaps:
                        continue
                    if base['stop_reason'] in {'NO_REGISTERED_EXPANSION', 'NO_ACTIONABLE_REGISTERED_READ'}:
                        own_request = router.compile(session.store.planning().accepted, [need], state['attempted'])
                        if own_request.get('reason') != base['stop_reason']:
                            continue
                    typed = session.codec.need.model_validate(need)
                    windows = router._windows(typed)
                    if not windows:
                        continue
                    executor._windows(spec, typed, windows)
                    record = view[ref_key(typed.locator_ref)]
                    document = record.payload.locators[0].document_id
                    prospective = [excerpt(executor.sources, spec, document, w.pdf_page,
                                           w.line_start, w.line_end)['payload'] for w in windows]
                    if _covers_alternative(packet, registry, facet, ranges, prospective):
                        selected = (need, sorted(gaps, key=ref_key)[0], windows)
                        break
                if selected is None:
                    continue
                need, gap, windows = selected
                proofs.append({'company_id': company, 'item_id': item.item_id, 'facet_id': facet.facet_id,
                    'gap_ref': gap, 'need_sha256': stable_sha256(need),
                    'read_windows': [w.model_dump(mode='json') for w in windows]})
                scoped.append((company, item.item_id, facet.facet_id, gap, binding, commit))
    if not proofs:
        return base
    base = dict(base, requirement_route={'policy': VERSION,
        'limits_sha256': stable_sha256(session.research_control.limits.model_dump(mode='json')),
        'request_sha256': stable_sha256(request), 'proofs': proofs,
        'authority': 'PROGRAM_REGISTERED_WINDOW_ASSOCIATION_NOT_MATERIAL_ACQUISITION'})
    boundaries = [ProgramLimitedBoundary(company_id=company, item_id=item, facet_id=facet,
        gap_ref=gap, input_revision=base['research_revision'],
        requirements_sha256=stable_sha256(binding.compiled.model_dump(mode='json')),
        source_lock_sha256=binding.source_lock_sha256, accepted_commit_id=commit['result']['operation_id'],
        acceptance_sha256=stable_sha256(commit['accepted_analysis']), stop_reason=base['stop_reason'],
        stop_context_sha256=stable_sha256(base)).model_dump(mode='json')
        for company, item, facet, gap, binding, commit in scoped]
    return dict(base, requirement_boundaries=boundaries)
