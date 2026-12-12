"""Recheck unchanged candidate content in a real target C3 before inheritance.

No cached PASS is trusted. Source and target program checks execute under the
current rules. Only explicit equal-physical-meaning choice rebindings are
allowed. The derived view is never stored as a new supplier receipt or commit.
"""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from finresearch.contracts.context_reuse import CandidateReuseRequest
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisPacketQuality
from finresearch.storage.local_paths import io_path, comparison_path
from finresearch.storage.research_store_v2 import encoded, references
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.candidates.context_candidates import load_candidate_bundle
from finresearch.workflow.candidates.context_candidate_validation import validate_candidate_findings, validate_candidate_items
from finresearch.workflow.choices.context_choices import build_choice_catalog
from finresearch.workflow.evidence.context_evidence import _slice, quote_ranges, ref_key
from finresearch.workflow.candidates.context_revisions import candidate_handle
from finresearch.workflow.orchestration.session_executor import atomic_artifact

VERSION = 'context_candidate_reuse_1'
PACKAGE = io_path(Path(__file__).resolve().parents[2])


def _inventory():
    return {p.relative_to(PACKAGE).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(PACKAGE.rglob('*.py'))}


IMPORTED_RULES = _inventory()


def _current_rules():
    actual = _inventory()
    if actual != IMPORTED_RULES:
        raise UnsafeResume('Reuse rules changed since import; restart the checker process')
    return actual


class _Choices:
    def __init__(self, context):
        self.context = context
        self.packet = context['canonical_packet']
        self.catalog = build_choice_catalog(context)
        self.records = {ref_key(r['ref']): r for r in self.packet['records']}
        self.memo = {}
        self.digests = {}
        self.facts = None
        if 'source_facts' in context['projection']['requested_schema'].get('properties', {}):
            from finresearch.workflow.choices.context_shared_choices import build_fact_catalog
            self.facts = build_fact_catalog(context)

    def meaning(self, namespace, identifier):
        key = namespace, identifier
        if key in self.memo:
            return self.memo[key]
        entry = (self.facts.choices if namespace == 'shared_facts' and self.facts is not None else
                 getattr(self.catalog, namespace, {})).get(identifier)
        if entry is None:
            raise ValueError('Undelivered choice: ' + namespace + ':' + identifier)
        value = entry.model_dump(mode='json')
        if namespace == 'references':
            value['payload'] = self.records[ref_key(entry.ref)]['payload']
        elif namespace == 'calculations':
            value['reference'] = self.meaning('references', value.pop('reference_choice_id'))
        elif namespace == 'sources':
            anchor = value.pop('anchor')
            if 'quote_id' in anchor:
                unit = next(u for u in self.packet['quote_units'] if u['quote_id'] == anchor['quote_id'])
                regions = quote_ranges(self.packet, unit)
            else:
                regions = [self.context['projection']['payload']['source_slices'][anchor['source_slice_id']]['origin']]
            value['anchor_kind'] = next(iter(anchor))
            value['parts'] = [_slice(self.packet, region).model_dump(mode='json') for region in regions]
            value['references'] = [self.meaning('references', r) for r in value.pop('reference_choice_ids')]
        elif namespace == 'source_groups':
            value['sources'] = [self.meaning('sources', s) for s in value.pop('source_choice_ids')]
        elif namespace == 'shared_facts':
            value = {'kind': entry.kind, 'exact_identity_sha256': entry.exact_identity_sha256,
                'canonical': self.meaning('calculations' if entry.kind == 'NUMBER' else 'sources', entry.canonical_choice_id)}
        self.memo[key] = value
        return value

    def digest(self, namespace, identifier):
        key = namespace, identifier
        if key not in self.digests:
            self.digests[key] = stable_sha256(self.meaning(namespace, identifier))
        return self.digests[key]

    def item_inputs(self, identifier):
        """All delivered choices of this item, including unused contrary data.

        Namespace-only renumbering is removed. Adding relevant material is a
        real input change even when the old selected sources still exist.
        """
        item = self.catalog.items[identifier]
        facets = {}
        for key, facet in item.facets.items():
            value = facet.model_dump(mode='json')
            for field, namespace in [('group_choice_ids', 'source_groups'), ('source_choice_ids', 'sources')]:
                value[field] = sorted(self.digest(namespace, v) for v in value[field])
            coverage = value.get('range_coverage')
            if coverage is not None:
                for field in ('complete_group_choice_ids', 'complete_source_choice_ids', 'partial_source_choice_ids'):
                    namespace = 'source_groups' if field == 'complete_group_choice_ids' else 'sources'
                    coverage[field] = sorted(self.digest(namespace, v) for v in coverage[field])
            facets[key] = value
        return {'parent_requirement_id': item.parent_requirement_id,
            'required_calculations': {slot: sorted(self.digest('calculations', c) for c in choices)
                for slot, choices in item.required_calculations.items()}, 'facets': facets}


def _rebind(view, before, after, mappings):
    """Change typed namespace fields only; prose and research choices stay exact."""
    fields = {'reference_choice_id': 'references', 'source_reference_choice_id': 'references',
        'calculation_choice_id': 'calculations', 'source_choice_id': 'sources',
        'group_choice_id': 'source_groups', 'fact_choice_id': 'shared_facts'}
    used = []
    def choice(namespace, old):
        new = mappings.get(namespace, {}).get(old, old)
        original, target = before.meaning(namespace, old), after.meaning(namespace, new)
        if original != target:
            raise ValueError('Choice physical identity or declared meaning changed: ' + namespace + ':' + old)
        used.append({'namespace': namespace, 'before': old, 'after': new, 'meaning_sha256': stable_sha256(original)})
        return new
    symbols = set(view.get('source_facts', {}))
    def visit(value):
        if isinstance(value, list):
            return [visit(v) for v in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, child in value.items():
            if key in fields:
                result[key] = choice(fields[key], child)
            elif key == 'reviewed_reference_choice_ids':
                result[key] = [choice('references', v) for v in child]
            elif key == 'source_facts':
                mapped = [(choice('shared_facts', k), visit(v)) for k, v in child.items()]
                if len({k for k, _ in mapped}) != len(mapped):
                    raise ValueError('Shared fact rebindings collide')
                result[key] = dict(mapped)
            elif key == 'record_id' and set(value) == {'record_id', 'version', 'kind'} and child in symbols:
                result[key] = choice('shared_facts', child)
            elif key == 'affected_record_ids':
                result[key] = [choice('shared_facts', v) if v in symbols else v for v in child]
            else:
                result[key] = visit(child)
        return result
    result = visit(view)
    result['catalog_sha256'] = after.catalog.digest
    if after.facts is not None:
        result['fact_catalog_sha256'] = after.facts.digest
    return result, sorted({encoded(row): row for row in used}.values(), key=encoded)


def _policy(context, item_ids, choices=None):
    """Exclude only run/source-lock wrapper IDs, retain actual rule contents."""
    raw, bound = context['canonical_packet'], context['requirements_binding']
    compiled = bound['compiled']
    reqs = [r for r in context['registry']['requirements'] if r['item_id'] in item_ids]
    slots = {s for r in reqs for s in r['required_calculation_slots']}
    choices = choices or _Choices(context)
    parents = {r['parent_requirement_id'] for r in compiled['items'] if r['item_id'] in item_ids}
    return {'spec': raw['spec'], 'company_id': raw['company_id'], 'requirements': reqs,
        'available_item_inputs': {item: choices.item_inputs(item) for item in sorted(item_ids)},
        'prepared_coverage': {k: v for k, v in context['projection']['payload']['prepared_coverage'].items()
            if v['item_id'] in item_ids},
        'parent_material_coverage': [r for r in raw['coverage'] if r['requirement_id'] in parents],
        'completion_rules': compiled['completion_rules'], 'policy_sha256': compiled['policy_sha256'],
        'compiler_revision': compiled['compiler_revision'],
        'items': [r for r in compiled['items'] if r['item_id'] in item_ids],
        'calculations': [{k: v for k, v in r.items() if k != 'obligation_id'}
            for r in compiled['calculations'] if r['calculation_slot'] in slots],
        'activation_definitions': [r for r in bound['activation_plan']['definitions'] if r['item_id'] in item_ids],
        'amount_rules': [r for r in (bound.get('amount_plan') or {}).get('rules', []) if r['item_id'] in item_ids],
        'system_prompt': context['projection']['system_prompt'],
        'message_format': context['projection'].get('message_format'),
        'contract_markers': {k: v for k, v in context['projection']['requested_schema'].items()
            if k.startswith('x-') and k != 'x-followup-candidates'},
        'followup_candidates': [r for r in context['projection']['requested_schema'].get('x-followup-candidates', [])
            if r['item_id'] in item_ids]}


def _inputs(prepared, context, view, item_mode, choices=None):
    from finresearch.workflow.analysis.context_analysis import decode_finding_view, decode_item_view
    keys = [(prepared.packet.company_id, row['item_id']) for row in view['items']]
    response, _, uses, bounds = (decode_item_view(prepared.packet, context, encoded(view), keys) if item_mode else
                               decode_finding_view(prepared.packet, context, encoded(view)))
    native = response.model_dump(mode='json')
    for key in ('operation_id', 'packet_sha256', 'input_revision'):
        native['proposal'].pop(key)
    from finresearch.workflow.evidence.context_adoption import candidate_view, closure
    full = response.model_dump(mode='json')
    records = candidate_view(context['canonical_packet'], full)
    local = []
    for m in response.proposal.mutations:
        if m.operation == 'CREATE':
            local.append({'record_id': m.local_id, 'version': 1, 'kind': m.payload.kind})
        elif m.operation == 'REVISE':
            local.append(dict(m.target.model_dump(mode='json'), version=m.target.version + 1))
    refs = [*local, *(r.model_dump(mode='json') for r in references(full))]
    # Mutation targets/reviewed refs refer to the input version; their payloads
    # are included separately even if removed in the proposed view.
    original = {ref_key(r['ref']): r['payload'] for r in context['canonical_packet']['records']}
    reached = {}
    for ref in refs:
        key = ref_key(ref)
        if key in records:
            reached.update(closure(records, [ref]))
        elif key in original:
            reached[key] = original[key]
    items = {i for m in view['mutations'] for i in m.get('payload', {}).get('answer_item_ids', [])}
    items.update(row['item_id'] for row in view['items'])
    items.update(v['item_id'] for v in view.get('source_facts', {}).values())
    items.update(m['payload']['item_id'] for m in view['mutations'] if m.get('payload', {}).get('item_id'))
    data = {'native_response': native, 'uses': [u.model_dump(mode='json') for u in uses],
        'boundaries': [b.model_dump(mode='json') for b in bounds], 'policy': _policy(context, items, choices),
        'dependency_payloads': [{'ref': list(k), 'payload': reached[k]} for k in sorted(reached)]}
    workset = context['projection']['payload'].get('planning_leaf_workset')
    if item_mode and workset:
        trees = [tree for tree in workset['trees'] if tree['answer_item_id'] in items]
        leaves = [node['id'] for tree in trees for node in tree['nodes'] if node['kind'] == 'LEAF']
        retained = workset.get('retained_answers', {})
        data['planning_leaves'] = {'trees': trees,
            'evidence': {leaf: workset['leaf_evidence'][leaf] for leaf in leaves},
            'retained': {leaf: retained[leaf] for leaf in leaves if leaf in retained},
            'answers': {item['item_id']: item['leaf_answers'] for item in view['items']}}
    return stable_sha256(data), response, uses, bounds


def evaluate_reuse(request, candidate, source_context, source_receipt, target_context):
    """Pure recheck. Stored APIs below additionally attest both original DBs/files.

    Ready means content may be frozen as input to an explicit future repair.
    It never authorizes sending, inherits a supplier reply or skips full C4.
    """
    request = CandidateReuseRequest.model_validate(request)
    rules = _current_rules()
    if (candidate_handle(candidate, run_sha256=source_context['requirements_binding']['run_sha256']) != request.source
            or stable_sha256(target_context) != request.target_context_sha256
            or target_context['requirements_binding']['run_sha256'] != request.target_run_sha256):
        raise UnsafeResume('Reuse source or target differs from its original binding')
    from finresearch.workflow.analysis.analysis_validation import _check_scoped_context
    prepared = SimpleNamespace(identity=request.target_identity,
        packet=AnalysisPacketQuality.model_validate(target_context['canonical_packet']),
        operation_id='analysis-' + request.target_identity.packet_sha256[:32])
    errors = []
    _check_scoped_context(prepared, prepared.packet, target_context, errors)
    from finresearch.workflow.analysis.context_analysis import registered_wire
    if errors or registered_wire(target_context) != candidate.parsed_response.wire_contract:
        raise UnsafeResume('Reuse target requires its actual complete registered analysis C3')
    roots = {u.unit_id: u for u in candidate.units if len(u.json_path.split('/')) == 3}
    if not set(request.unit_ids) <= set(roots):
        raise ValueError('Reuse requires explicit actual candidate root units')
    from finresearch.workflow.projection.context_projection import candidate_projection_checks
    with candidate_projection_checks():
        before, after = _Choices(source_context), _Choices(target_context)
        for namespace, pairs in request.choice_rebindings.items():
            for old, new in pairs.items():
                if before.meaning(namespace, old) != after.meaning(namespace, new):
                    raise ValueError('Explicit rebinding cannot substitute a different source, range, version or choice meaning')
        reports = []
        if any(roots[u].json_path.startswith('/items/') for u in request.unit_ids):
            reports.append(validate_candidate_items(candidate, source_context, source_receipt))
        if any(not roots[u].json_path.startswith('/items/') for u in request.unit_ids):
            reports.append(validate_candidate_findings(candidate, source_context, source_receipt))
        rows = {row['unit_id']: row for report in reports for row in report['units']}
        results = []
        source_prepared = SimpleNamespace(identity=candidate.binding.identity,
            packet=AnalysisPacketQuality.model_validate(source_context['canonical_packet']))
        for identifier in request.unit_ids:
            root, prior = roots[identifier], rows.get(identifier)
            row = {'unit_id': identifier, 'json_path': root.json_path, 'body_sha256': root.body_sha256,
                'source_scope_unit_ids': prior['declared_scope_unit_ids'] if prior else [],
                'status': 'SOURCE_NOT_PASSED', 'source_check_status': prior['status'] if prior else 'UNSUPPORTED_SCOPE',
                'derived_target_view': None, 'choice_rebindings_applied': [], 'source_input_sha256': None,
                'target_input_sha256': None, 'target_checks': None, 'errors': [], 'ready_as_repair_input': False}
            results.append(row)
            if prior is None or prior['status'] not in {'ITEM_CHECKS_PASSED', 'FINDING_MECHANICS_PASSED'}:
                continue
            item_mode = root.json_path.startswith('/items/')
            try:
                view, applied = _rebind(prior['derived_view'], before, after, request.choice_rebindings)
                row.update(derived_target_view=view, choice_rebindings_applied=applied)
                old_sig, _, _, _ = _inputs(source_prepared, source_context, prior['derived_view'], item_mode, before)
                new_sig, response, uses, bounds = _inputs(prepared, target_context, view, item_mode, after)
                row.update(source_input_sha256=old_sig, target_input_sha256=new_sig)
                if old_sig != new_sig:
                    row.update(status='CHANGED_RESOLVED_INPUTS', errors=['Resolved content, policy or dependency payloads changed'])
                    continue
                from finresearch.workflow.analysis.analysis_validation import validate_finding_scope, validate_item_scope
                if item_mode:
                    keys = [(prepared.packet.company_id, view['items'][0]['item_id'])]
                    mechanics = validate_item_scope(prepared, response, keys, context=target_context)
                    from finresearch.workflow.evidence.context_adoption import validate_item_adoption
                    adoption = validate_item_adoption(target_context['canonical_packet'], target_context['projection'],
                        target_context['registry']['requirements'], response.model_dump(mode='json'),
                        [u.model_dump(mode='json') for u in uses], keys, registry=target_context['registry'],
                        finding_boundaries=[b.model_dump(mode='json') for b in bounds])
                    passed = mechanics['scope_accepted'] and adoption['scope_accepted']
                    row['target_checks'] = {'mechanics': mechanics, 'adoption': adoption}
                else:
                    refs = [{'record_id': m.local_id, 'version': 1, 'kind': m.payload.kind} if m.operation == 'CREATE'
                        else dict(m.target.model_dump(mode='json'), version=m.target.version + 1)
                        for m in response.proposal.mutations if m.operation in {'CREATE', 'REVISE'}]
                    check = validate_finding_scope(prepared, response, refs, context=target_context)
                    passed = check['scope_accepted']
                    row['target_checks'] = check
                row.update(status='READY_AS_REPAIR_INPUT' if passed else 'TARGET_CHECKS_FAILED', ready_as_repair_input=passed)
            except ValueError as exc:
                row.update(status='BINDING_CHANGED_OR_NOT_TRANSFERABLE', errors=[str(exc)])
    content = {'contract_revision': VERSION, 'request': request.model_dump(mode='json'),
        'source_rule_inventory': rules, 'source_check_ids': [r['validation_id'] for r in reports], 'units': results,
        'authority': 'RECHECKED_UNCHANGED_CONTENT_ELIGIBILITY_NOT_REPAIR_OR_ACCEPTANCE',
        'checks_replayed': True, 'checks_skipped': False, 'scope_frozen_before_send': False,
        'execution_allowed': False, 'reuse_authorized': False, 'semantic_certification': False,
        'not_checked': ['RESOURCE_AND_SEND_AUTHORIZATION', 'EXPLICIT_REPAIR_AND_COMPOSITION',
                        'GLOBAL_C4_CAS_C5_C6', 'SEMANTICS']}
    if _current_rules() != rules:
        raise UnsafeResume('Reuse rules changed during checking')
    return {'proof_id': 'candidate-reuse-' + stable_sha256(content)[:40], **content}


def _registered_context(session, assembler, identity):
    """Read original C3/messages and C2 authority, including terminal tasks."""
    if assembler.session is not session:
        raise UnsafeResume('Reuse reader requires its original session assembler')
    assembler.sources.validate_stored_session(session)
    actual, raw = session.read_packet_artifact(identity.work_item_id)
    if actual != identity:
        raise UnsafeResume('Reuse target is not the original registered analysis identity')
    from finresearch.workflow.analysis.context_analysis import load_context, verify_task_ingress
    context = load_context(session.directory, identity, session.codec.packet.model_validate(raw))
    if context is None:
        raise UnsafeResume('Reuse requires the original registered C3')
    verify_task_ingress(session.directory, session.store.task()['manifest'], context.get('analysis_ingress'))
    from finresearch.workflow.evidence.context_requirement_store import verify_requirement_binding
    with session.store.transaction() as conn:
        verify_requirement_binding(session.store, conn, session.codec.packet.model_validate(raw), context)
    messages = json.loads((session.directory / 'analysis_messages' / (identity.prompt_sha256 + '.json')).read_text('utf8'))
    if stable_sha256(messages) != identity.prompt_sha256 or messages != context['projection']['messages']:
        raise UnsafeResume('Reuse target original messages changed')
    return context


def _stored(request, source_session, source_assembler, target_session, target_assembler):
    if comparison_path(source_session.source_root) != comparison_path(target_session.source_root):
        raise UnsafeResume('Reuse requires source and target from the same original project')
    candidate, _ = load_candidate_bundle(source_session, source_assembler, request.source.candidate_id)
    with task_lock(source_session.lock_path):
        source = _registered_context(source_session, source_assembler, candidate.binding.identity)
        receipt = source_session.store.work(candidate.binding.identity.work_item_id)['receipt']
    with task_lock(target_session.lock_path):
        target = _registered_context(target_session, target_assembler, request.target_identity)
    return candidate, source, receipt, target


def save_reuse(request, *, source_session, source_assembler, target_session, target_assembler):
    """Explicit input-eligibility audit only. No model send, resume or CAS."""
    request = CandidateReuseRequest.model_validate(request)
    args = _stored(request, source_session, source_assembler, target_session, target_assembler)
    proof = evaluate_reuse(request, *args)
    with task_lock(target_session.lock_path):
        source_assembler.sources.validate_stored_session(source_session)
        target = _registered_context(target_session, target_assembler, request.target_identity)
        if stable_sha256(target) != request.target_context_sha256:
            raise UnsafeResume('Reuse target changed before proof persistence')
        atomic_artifact(target_session.directory / 'analysis_candidate_reuse' / (proof['proof_id'] + '.json'), encoded(proof))
    return proof


def load_reuse(target_session, target_assembler, proof_id, *, source_session, source_assembler):
    prefix = 'candidate-reuse-'
    if (not proof_id.startswith(prefix) or len(proof_id) != len(prefix) + 40
            or any(c not in '0123456789abcdef' for c in proof_id[len(prefix):])):
        raise ValueError('Invalid reuse proof identity')
    with task_lock(target_session.lock_path):
        target_assembler.sources.validate_stored_session(target_session)
        path = target_session.directory / 'analysis_candidate_reuse' / (proof_id + '.json')
        actual = json.loads(path.read_text('utf8'))
    request = CandidateReuseRequest.model_validate(actual['request'])
    expected = evaluate_reuse(request, *_stored(request, source_session, source_assembler, target_session, target_assembler))
    if actual != json.loads(encoded(expected)) or expected['proof_id'] != proof_id:
        raise UnsafeResume('Reuse proof differs from original source/target reconstruction and current rules')
    return actual
