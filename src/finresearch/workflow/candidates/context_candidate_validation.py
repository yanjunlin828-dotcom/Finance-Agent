"""Receipt-bound derived finding/item checks, never a supplier reply.

Each view retains the original complete C3 and explicit dependency/lifecycle
choices. The original compilers and finding validator execute the checks.
Item adoption uses the original explicit item rules. Semantics, freshness,
repair and final acceptance stay separate.
"""
import copy
from dataclasses import dataclass
import hashlib
import json
from types import SimpleNamespace

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisPacketQuality
from finresearch.contracts.context_candidates import SHARED_VERSION
from finresearch.storage.research_store_v2 import encoded, references
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.candidates.context_candidates import CandidateCapture, assess_candidate
from finresearch.workflow.choices.context_choices import build_choice_catalog
from finresearch.workflow.evidence.context_evidence import ref_key

RULES = {'version': 'candidate-finding-checks-1',
    'view': 'ORIGINAL_RECEIPT_EXPLICIT_CLOSURE_WITH_FULL_C3',
    'checks': 'ORIGINAL_COMPILER_AND_SCOPED_FINDING_MECHANICS',
    'acceptance': False, 'reuse': False}
ITEM_RULES = {**RULES, 'version': 'candidate-item-checks-1',
    'checks': 'ORIGINAL_SCOPED_FINDING_CONTENT_ACTIVATION_ADOPTION_AND_ATTRIBUTION'}


@dataclass(frozen=True)
class ChoiceScopeInput:
    """Checking data, not a CandidateRecord, supplier receipt or acceptance."""
    identifier: str
    digest: str
    binding: dict
    canonical_identity: object
    response: object
    units: tuple
    actions: dict
    assessment: dict
    input_origin: str | None = None


def _body(raw, pointer):
    value = raw
    for key in pointer.split('/')[1:]:
        key = key.replace('~1', '/').replace('~0', '~')
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def validate_candidate_findings(record, context, receipt):
    """Pure replay against this original receipt; no model, graph or DB writes.

    Callers reading disk must use load_candidate_bundle first. Runtime capture
    already owns the registered prepared/receipt. Rebuilding here also rejects
    forged units, dependencies or view bodies before any scoped check executes.
    """
    from finresearch.workflow.projection.context_projection import candidate_projection_checks
    with candidate_projection_checks():
        return _validate_candidate_scopes(record, context, receipt)


def validate_candidate_items(record, context, receipt):
    """Per-item checking of this original receipt, never global acceptance."""
    from finresearch.workflow.projection.context_projection import candidate_projection_checks
    with candidate_projection_checks():
        return _validate_candidate_scopes(record, context, receipt, item_mode=True)


def scope_selector(raw, units, declared_action_targets, catalog, packet, *, item_mode=False):
    """Original extended closure over real or explicitly derived compiler input."""
    units = {u.unit_id: u for u in units}
    roots = {key: u for key, u in units.items() if len(u.json_path.split('/')) == 3}
    current = {ref_key(r.ref): r.payload for r in packet.records}
    action_targets = {key: catalog.references[key].ref.record_id
        for key in declared_action_targets if key in catalog.references}
    local_targets = {}
    for unit in roots.values():
        body = _body(raw, unit.json_path)
        if unit.json_path.startswith('/source_facts/'):
            local_targets[unit.json_path.split('/')[2].replace('~1', '/').replace('~0', '~')] = unit.unit_id
        elif unit.json_path.startswith('/mutations/') and body['operation'] == 'CREATE':
            local_targets[body['local_id']] = unit.unit_id

    def closure(root):
        reached, pending = set(), [root.unit_id]
        if item_mode:
            item = _body(raw, root.json_path)['item_id']
            pending.extend(u.unit_id for u in roots.values() if u.json_path.startswith('/needs/')
                and item in _body(raw, u.json_path)['answer_item_ids'])
        while pending:
            identifier = pending.pop()
            if identifier in reached:
                continue
            reached.add(identifier)
            pending.extend(units[identifier].dependencies)
            # Explicit extra relations belong to the target's original scope.
            body = _body(raw, units[identifier].json_path)
            payload = body.get('payload', {}) if isinstance(body, dict) else {}
            if payload.get('kind') == 'GAP':
                # These are explicit string targets, not typed version refs.
                # Include their raw definitions without changing the archived
                # CandidateRecord graph or inventing a typed support relation.
                pending.extend(local_targets[target] for target in payload['affected_record_ids'] if target in local_targets)
            if units[identifier].json_path.startswith('/mutations/') and len(units[identifier].json_path.split('/')) == 3:
                for other in roots.values():
                    if not other.json_path.startswith('/extra_relations/'):
                        continue
                    target = _body(raw, other.json_path)['judgment']
                    if (target['kind'] == 'LOCAL' and body.get('operation') == 'CREATE'
                            and target['local_id'] == body.get('local_id') or
                            target['kind'] == 'REVISED' and body.get('operation') == 'REVISE'
                            and target['reference_choice_id'] == body.get('reference_choice_id')):
                        pending.append(other.unit_id)
            # Keep explicit lifecycle changes affecting even transitive old
            # references: omitting WITHDRAW/REVISE could falsely revive a head.
            external, seen = list(units[identifier].declared_external_refs), set()
            while external:
                ref = external.pop()
                key = ref_key(ref)
                if key in seen:
                    continue
                seen.add(key)
                for choice, target_id in action_targets.items():
                    if target_id == key[0]:
                        pending.extend(declared_action_targets[choice])
                payload = current.get(key)
                if payload is not None:
                    external.extend(r.model_dump(mode='json') for r in references(payload.model_dump(mode='json')))
        return reached

    return closure


def scope_view(raw, root, selected, roots, *, item_mode=False):
    """Original scoped compiler view and source-path mapping; never a reply."""
    view = copy.deepcopy(raw)
    paths = {}
    for field in ('mutations', 'extra_relations'):
        selected_roots = sorted((u for u in selected if u.unit_id in roots and
            u.json_path.startswith('/' + field + '/')), key=lambda u: int(u.json_path.split('/')[2]))
        view[field] = [copy.deepcopy(_body(raw, u.json_path)) for u in selected_roots]
        paths.update({'/' + field + '/' + str(index): u.json_path for index, u in enumerate(selected_roots)})
    if raw['wire_contract'] == 'CONTEXT_ANALYSIS_CHOICES_2':
        view['source_facts'] = {key: value for key, value in view['source_facts'].items()
            if any(u.json_path == '/source_facts/' + str(key).replace('~', '~0').replace('/', '~1') for u in selected)}
        paths.update({u.json_path: u.json_path for u in selected if u.json_path.startswith('/source_facts/')})
    # These duties are explicitly NOT checked here. No new item evaluation,
    # adoption, need or stop decision is invented to complete a response.
    for field in ('items', 'needs', 'need_evaluations'):
        view[field] = []
    if item_mode:
        view['items'] = [copy.deepcopy(_body(raw, root.json_path))]
        paths['/items/0'] = root.json_path
        needs = sorted((u for u in selected if u.unit_id in roots and u.json_path.startswith('/needs/')),
                       key=lambda u: int(u.json_path.split('/')[2]))
        view['needs'] = [copy.deepcopy(_body(raw, u.json_path)) for u in needs]
        paths.update({'/needs/' + str(i): u.json_path for i, u in enumerate(needs)})
    return view, paths


def _validate_candidate_scopes(record, context, receipt, *, item_mode=False):
    from finresearch.workflow.analysis.context_analysis import registered_wire
    if registered_wire(context) != record.parsed_response.wire_contract:
        raise UnsafeResume('Scoped candidate requires its original registered analysis ingress')
    prepared = SimpleNamespace(context=context, identity=record.binding.identity)
    catalog = build_choice_catalog(context)
    capture = CandidateCapture(prepared, receipt)
    capture.observe(catalog, record.parsed_response)
    if capture.record != record:
        raise UnsafeResume('Scoped candidate differs from original receipt-bound reconstruction')
    assessment = assess_candidate(record)
    view=ChoiceScopeInput(record.candidate_id,record.digest,record.binding.model_dump(mode='json'),
        record.binding.identity,record.parsed_response,record.units,record.declared_action_targets,
        assessment.model_dump(mode='json'))
    return evaluate_choice_scopes(view,context,item_mode=item_mode,catalog=catalog)


def evaluate_choice_scopes(checking,context,*,item_mode=False,unit_ids=None,catalog=None):
    """Shared mechanics over already verified original or derived checking data."""
    if type(checking) is not ChoiceScopeInput:raise TypeError('Explicit choice checking view required')
    packet = AnalysisPacketQuality.model_validate(context['canonical_packet'])
    prepared=SimpleNamespace(context=context,identity=checking.canonical_identity,packet=packet,
        operation_id='analysis-'+checking.canonical_identity.packet_sha256[:32])
    eligible = {r['unit_id']:r['eligible_for_further_validation'] for r in checking.assessment['units']}
    raw = checking.response.model_dump(mode='json')
    units = {u.unit_id: u for u in checking.units}
    roots = {u.unit_id: u for u in checking.units if len(u.json_path.split('/')) == 3}
    item_ids = [row['item_id'] for row in raw['items']]
    if catalog is None:catalog=build_choice_catalog(context)
    if catalog.digest!=checking.response.catalog_sha256:
        raise UnsafeResume('Scoped checking data uses another source catalog')
    closure = scope_selector(raw, checking.units, checking.actions, catalog, packet, item_mode=item_mode)
    if unit_ids is not None and (not unit_ids or not set(unit_ids)<=set(roots)):
        raise ValueError('Explicit scoped check roots must belong to this checking view')

    results = []
    for root in sorted(roots.values(), key=lambda u: u.json_path):
        if unit_ids is not None and root.unit_id not in unit_ids:continue
        body = _body(raw, root.json_path)
        finding = (root.json_path.startswith('/items/') if item_mode else
            root.json_path.startswith('/source_facts/') or
            root.json_path.startswith('/mutations/') and body['operation'] in {'CREATE', 'REVISE'})
        if not finding:
            continue
        reached = closure(root)
        selected = sorted((units[i] for i in reached), key=lambda u: u.json_path)
        row = {'unit_id': root.unit_id, 'json_path': root.json_path, 'body_sha256': root.body_sha256,
            'declared_scope_unit_ids': [u.unit_id for u in selected],
            'blocked_unit_ids': [u.unit_id for u in selected if not eligible[u.unit_id]],
            'status': 'BLOCKED_ELIGIBILITY', 'derived_view': None, 'derived_view_sha256': None,
            'derived_to_original_paths': {}, 'normalization': None, 'finding_report': None,
            'decoding_failure': None, 'errors': []}
        results.append(row)
        if item_mode:
            row.update(item_id=body['item_id'], item_report=None)
            if item_ids.count(body['item_id']) != 1:
                row.update(status='BLOCKED_ITEM_IDENTITY', errors=['Original candidate duplicates this item identity'])
                continue
        if row['blocked_unit_ids']:
            continue
        view, paths = scope_view(raw, root, selected, roots, item_mode=item_mode)
        row.update(derived_view=view, derived_view_sha256=hashlib.sha256(encoded(view).encode()).hexdigest(),
                   derived_to_original_paths=paths)
        from finresearch.workflow.analysis.context_analysis import decode_finding_view, decode_item_view
        from finresearch.workflow.analysis.analysis_validation import validate_finding_scope
        try:
            if item_mode:
                keys = [(packet.company_id, body['item_id'])]
                response, mapping, uses, boundaries = decode_item_view(packet, context, encoded(view), keys)
            else:
                response, mapping, _, _ = decode_finding_view(packet, context, encoded(view))
        except ValueError as exc:
            path = getattr(exc, 'path', None)
            pointer = ''.join('/' + str(p).replace('~', '~0').replace('/', '~1') for p in path) if path is not None else None
            prefix = max((p for p in paths if pointer is not None and
                (pointer == p or pointer.startswith(p + '/'))), key=len, default=None)
            row.update(status='FAILED_DECODING', errors=[str(exc)], decoding_failure={
                'exception_type': type(exc).__name__, 'code': getattr(exc, 'code', None),
                'derived_path': pointer, 'original_path': paths[prefix] + pointer[len(prefix):] if prefix else None,
                'scope': 'THIS_DERIVED_VIEW_NOT_A_GLOBAL_DIAGNOSTIC'})
            continue
        if item_mode:
            from finresearch.workflow.analysis.analysis_validation import validate_item_scope
            from finresearch.workflow.evidence.context_adoption import validate_item_adoption
            mechanics = validate_item_scope(prepared, response, keys, context=context)
            try:
                adoption = validate_item_adoption(context['canonical_packet'], context['projection'],
                    context['registry']['requirements'], response.model_dump(mode='json'),
                    [u.model_dump(mode='json') for u in uses], keys, registry=context['registry'],
                    finding_boundaries=[b.model_dump(mode='json') for b in boundaries])
            except ValueError as exc:
                row.update(status='FAILED_ITEM_CHECKS', normalization=mapping,
                    item_report={'mechanics': mechanics, 'adoption': None}, errors=[*mechanics['errors'], str(exc)])
                continue
            passed = mechanics['scope_accepted'] and adoption['scope_accepted']
            row.update(status='ITEM_CHECKS_PASSED' if passed else 'FAILED_ITEM_CHECKS', normalization=mapping,
                item_report={'mechanics': mechanics, 'adoption': adoption},
                errors=list(dict.fromkeys([*mechanics['errors'], *adoption['checks']['errors']])))
            continue
        refs = []
        for mutation in response.proposal.mutations:
            if mutation.operation == 'CREATE':
                refs.append({'record_id': mutation.local_id, 'version': 1, 'kind': mutation.payload.kind})
            elif mutation.operation == 'REVISE':
                refs.append(dict(mutation.target.model_dump(mode='json'), version=mutation.target.version + 1))
        report = validate_finding_scope(prepared, response, refs, context=context)
        row.update(status='FINDING_MECHANICS_PASSED' if report['scope_accepted'] else 'FAILED_FINDING_MECHANICS',
            finding_report=report, normalization=mapping, errors=report['errors'])
    rules = ITEM_RULES if item_mode else RULES
    content = {'contract_revision': rules['version'], 'candidate_id': checking.identifier,
        'candidate_sha256': checking.digest, 'binding': checking.binding,
        'rules_sha256': stable_sha256(rules), 'assessment_sha256': stable_sha256(checking.assessment),
        'authority': 'DERIVED_SCOPED_CHECKS_NOT_SUPPLIER_REPLY_OR_ACCEPTANCE', 'units': results,
        'scope_basis': ['CANDIDATE_DECLARED_DEPENDENCIES', 'EXPLICIT_JUDGMENT_EXTRA_RELATIONS',
                        'EXPLICIT_GAP_AFFECTED_RECORD_IDS', 'EXPLICIT_LIFECYCLE_ACTIONS'],
        'full_response_accepted': False, 'execution_allowed': False, 'reuse_authorized': False,
        'not_checked': ['ITEM_ADOPTION_ATTRIBUTION_AND_SUFFICIENCY', 'GLOBAL_CONSISTENCY_AND_CAS',
                        'BINDING_FRESHNESS_FOR_REUSE', 'SEMANTICS', 'REPAIR_AUTHORIZATION', 'AUTHOR_AND_PUBLICATION']}
    if item_mode:
        content.update(missing_item_ids=sorted({i.item_id for i in packet.spec.answer_items
            if packet.company_id in i.company_ids} - set(item_ids)),
            duplicate_item_ids=sorted({i for i in item_ids if item_ids.count(i) > 1}),
            not_checked=['GLOBAL_ITEM_COVERAGE_AND_PARENT_SUFFICIENCY', 'NEED_EVALUATIONS_AND_GLOBAL_DECISIONS',
                         'GLOBAL_CONSISTENCY_AND_CAS', 'BINDING_FRESHNESS_FOR_REUSE', 'SEMANTICS',
                         'REPAIR_AUTHORIZATION', 'AUTHOR_AND_PUBLICATION'])
    if checking.input_origin is not None:content['input_origin']=checking.input_origin
    prefix = 'candidate-items-' if item_mode else 'candidate-findings-'
    return {'validation_id': prefix + stable_sha256(content)[:40], **content}


def load_candidate_findings(session, assembler, candidate_id):
    """Read-only original-bundle rebuild; tampered or stale reports fail shut."""
    from finresearch.workflow.candidates.context_candidates import load_candidate_bundle
    from finresearch.workflow.analysis.context_analysis import load_context
    from finresearch.storage.session_store import task_lock
    record, _ = load_candidate_bundle(session, assembler, candidate_id)
    identity, raw_packet = session.read_packet_artifact(record.binding.identity.work_item_id)
    context = load_context(session.directory, identity, session.codec.packet.model_validate(raw_packet))
    receipt = session.store.work(identity.work_item_id)['receipt']
    expected = validate_candidate_findings(record, context, receipt)
    path = session.directory / 'analysis_candidates/finding_checks' / candidate_id / (expected['validation_id'] + '.json')
    with task_lock(session.lock_path):
        assembler.sources.validate_stored_session(session)
        actual = json.loads(path.read_text('utf8'))
    # JSON normalization handles tuples from the original decoder consistently.
    if actual != json.loads(encoded(expected)):
        raise UnsafeResume('Candidate finding checks differ from original receipt-bound scoped replay')
    return actual


def load_candidate_items(session, assembler, candidate_id):
    """Original-source/receipt rebuild of saved item checks; no task resume."""
    from finresearch.workflow.candidates.context_candidates import load_candidate_bundle
    from finresearch.workflow.analysis.context_analysis import load_context
    from finresearch.storage.session_store import task_lock
    record, _ = load_candidate_bundle(session, assembler, candidate_id)
    identity, raw_packet = session.read_packet_artifact(record.binding.identity.work_item_id)
    context = load_context(session.directory, identity, session.codec.packet.model_validate(raw_packet))
    receipt = session.store.work(identity.work_item_id)['receipt']
    expected = validate_candidate_items(record, context, receipt)
    path = session.directory / 'analysis_candidates/item_checks' / candidate_id / (expected['validation_id'] + '.json')
    with task_lock(session.lock_path):
        assembler.sources.validate_stored_session(session)
        actual = json.loads(path.read_text('utf8'))
    if actual != json.loads(encoded(expected)):
        raise UnsafeResume('Candidate item checks differ from original receipt-bound scoped replay')
    return actual
