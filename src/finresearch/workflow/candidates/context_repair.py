"""Freeze offline repair preparation. This is not the sender or C4 carrier.

The base C3, explicit root dispositions, inherited content, partial reply
grammar and prospective resources are pinned before a managed target call.
An eventual sender must bind this preparation into its actual request; the
existing complete-response pipeline is never silently reinterpreted.
"""
import copy
import json
import time
from decimal import Decimal

from finresearch.contracts.context_repair import RepairScopeRequest, RepairDelta
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.candidates.context_revisions import _inventory, _value, _parts
from finresearch.workflow.candidates.context_reuse import load_reuse, _stored, _current_rules
from finresearch.workflow.orchestration.session_executor import atomic_artifact

VERSION = 'context_repair_scope_1'


def _owner_resolver(context, *, mutations=(), needs=(), reference_bindings=None, catalog=None):
    """Resolve native root ownership for both frozen permissions and deltas.

    Parent requirements describe the item's hierarchy, not permission to edit
    all siblings when explicit item IDs are present. Indirect roots obtain
    their owners from the actual declared judgment/need, never from prose.
    """
    from finresearch.workflow.choices.context_choices import build_choice_catalog
    packet = context['canonical_packet']
    bindings = reference_bindings or {}
    current = {r['ref']['record_id']: r['payload'] for r in packet['records']}
    all_needs = [*packet.get('material_needs', []), *packet.get('research_needs', []), *needs]

    def direct(body):
        payload = body.get('payload') or body
        owners = set(payload.get('answer_item_ids', ())) | set(body.get('answer_item_ids', ()))
        for value in (body, payload):
            if value.get('item_id'):
                owners.add(value['item_id'])
        if not owners:
            parents = set(payload.get('answer_requirement_ids', ())) | set(body.get('answer_requirement_ids', ()))
            owners.update(i['item_id'] for i in packet['spec']['answer_items']
                if packet['company_id'] in i['company_ids'] and i['parent_requirement_id'] in parents)
        return owners

    def resolve(section, body):
        nonlocal catalog
        if section == 'extra_relations':
            ref = body.get('judgment', {})
            choice = bindings.get(ref.get('reference_choice_id'), ref.get('reference_choice_id'))
            if ref.get('kind') == 'LOCAL':
                targets = [m for m in mutations if m.get('operation') == 'CREATE'
                    and m.get('local_id') == ref.get('local_id')]
            elif ref.get('kind') == 'REVISED':
                targets = [m for m in mutations if m.get('operation') == 'REVISE'
                    and bindings.get(m.get('reference_choice_id'), m.get('reference_choice_id')) == choice]
            elif ref.get('kind') == 'EXISTING':
                if catalog is None:
                    catalog = build_choice_catalog(context)
                reference = catalog.references.get(choice)
                targets = [current[reference.ref.record_id]] if reference is not None and reference.ref.record_id in current else []
            else:
                targets = []
            return direct(targets[0]) if len(targets) == 1 else set()
        if section == 'need_evaluations':
            owners = [direct(n) for n in all_needs if n.get('local_id') == body.get('need_id')]
            return owners[0] if owners and all(o == owners[0] for o in owners) else set()
        return direct(body)

    return resolve


def _protected_body(candidate, unit, row, proof):
    field, key = _parts(unit.json_path)
    view = row['derived_target_view']
    original = _value(candidate.parsed_response.model_dump(mode='json'), unit.json_path)
    bindings = proof['request']['choice_rebindings']
    if field == 'source_facts':
        target_key = bindings.get('shared_facts', {}).get(key, key)
        return copy.deepcopy(view[field][target_key])
    if field == 'items':
        return copy.deepcopy(next(v for v in view[field] if v['item_id'] == original['item_id']))
    if field == 'mutations':
        def same(value):
            if value['operation'] != original['operation']:
                return False
            if original['operation'] == 'CREATE':
                return value['local_id'] == original['local_id']
            old = original['reference_choice_id']
            return value['reference_choice_id'] == bindings.get('references', {}).get(old, old)
        return copy.deepcopy(next(v for v in view[field] if same(v)))
    raise ValueError('This root has no independent reusable-content certificate')


def build_scope(request, candidate, proof, target_context):
    """Pure preparation. Stored APIs below attest original DBs/receipt/files."""
    request = RepairScopeRequest.model_validate(request)
    content = {k: v for k, v in proof.items() if k != 'proof_id'}
    if (proof['proof_id'] != 'candidate-reuse-' + stable_sha256(content)[:40]
            or proof['proof_id'] != request.reuse_proof_id
            or proof['request']['source']['candidate_id'] != candidate.candidate_id
            or proof['request']['source']['candidate_sha256'] != candidate.digest
            or proof['request']['target_context_sha256'] != stable_sha256(target_context)
            or proof['source_rule_inventory'] != _current_rules()):
        raise UnsafeResume('Repair preparation requires its exact current source/target reuse proof')
    roots, units = _inventory(candidate)
    dispositions = {d.unit_id: d.action for d in request.dispositions}
    if set(dispositions) != set(roots):
        raise ValueError('Repair must explicitly account for every original root')
    rows = {r['unit_id']: r for r in proof['units']}
    owner = {i: next(r for r, u in roots.items() if units[i].json_path == u.json_path
        or units[i].json_path.startswith(u.json_path + '/')) for i in units}
    raw = candidate.parsed_response.model_dump(mode='json')
    target_packet = target_context['canonical_packet']
    target_items = {i['item_id']: i for i in target_packet['spec']['answer_items']
                    if target_packet['company_id'] in i['company_ids']}
    protected, editable, removed, editable_items = [], [], [], set()
    bindings = proof['request']['choice_rebindings']
    owners = _owner_resolver(target_context, mutations=raw['mutations'], needs=raw['needs'],
        reference_bindings=bindings.get('references', {}))
    for identifier, root in sorted(roots.items(), key=lambda p: p[1].json_path):
        field, key = _parts(root.json_path)
        body = _value(raw, root.json_path)
        target_key = bindings.get('shared_facts', {}).get(key, key) if field == 'source_facts' else key
        slot = {'unit_id': identifier, 'section': field, 'source_path': root.json_path,
            'source_body_sha256': root.body_sha256, 'target_key': target_key, 'identity_fields': {}}
        if field == 'items':
            slot['identity_fields'] = {'item_id': body['item_id']}
        elif field == 'mutations':
            slot['identity_fields'] = {'operation': body['operation']}
            name = 'local_id' if body['operation'] == 'CREATE' else 'reference_choice_id'
            value = body[name]
            slot['identity_fields'][name] = bindings.get('references', {}).get(value, value) if name == 'reference_choice_id' else value
        if dispositions[identifier] == 'PRESERVE':
            row = rows.get(identifier)
            if row is None or not row['ready_as_repair_input']:
                raise ValueError('Unvalidated or failed content cannot be protected: ' + root.json_path)
            dependencies = {owner[u] for u in row['source_scope_unit_ids']}
            if any(dispositions[u] != 'PRESERVE' for u in dependencies):
                raise ValueError('Protected consumer depends on an editable/removed root: ' + root.json_path)
            kept = _protected_body(candidate, root, row, proof)
            protected.append({**slot, 'target_body': kept, 'target_body_sha256': stable_sha256(kept),
                'target_input_sha256': row['target_input_sha256'], 'dependency_root_ids': sorted(dependencies)})
            continue
        editable_items.update(owners(field, body))
        if dispositions[identifier] == 'REPLACE':
            editable.append(slot)
        else:
            removed.append(slot)
    if not editable_items <= set(target_items):
        raise ValueError('Repair editable owners are outside the frozen company/item scope')
    for addition in request.additions:
        if not set(addition.allowed_item_ids) <= editable_items:
            raise ValueError('New roots cannot broaden repair to independent protected questions')
    base_schema = target_context['projection']['schema']
    properties = base_schema['properties']
    replacement_schemas = {}
    for slot in editable:
        field_schema = properties[slot['section']]
        schema = (field_schema.get('properties', {}).get(slot['target_key'], field_schema.get('additionalProperties'))
                  if slot['section'] == 'source_facts' else field_schema['items'])
        if not isinstance(schema, dict):
            raise ValueError('Undelivered fact symbols require explicit REMOVE/ADD, not silent replacement')
        fixed = {'type': 'object', 'properties': {k: {'const': v} for k, v in slot['identity_fields'].items()},
                 'required': list(slot['identity_fields'])}
        replacement_schemas[slot['unit_id']] = {'allOf': [copy.deepcopy(schema), fixed]}
    static = {'contract_revision': VERSION, 'request': request.model_dump(mode='json'),
        'source': proof['request']['source'], 'target_base_identity': proof['request']['target_identity'],
        'target_base_context_sha256': proof['request']['target_context_sha256'],
        'target_base_schema_sha256': stable_sha256(base_schema),
        'protected': protected, 'editable': editable, 'removed': removed,
        'editable_item_ids': sorted(editable_items), 'base_wire_contract': raw['wire_contract'],
        'required_final_item_ids': sorted(target_items), 'source_rule_inventory': _current_rules(),
        'must_revalidate_protected_scopes_after_composition': True,
        'actual_sender_contract_bound': False, 'execution_allowed': False, 'formal_acceptance_granted': False}
    scope_id = 'repair-scope-' + stable_sha256(static)[:40]
    schema = {'type': 'object', 'additionalProperties': False, '$defs': copy.deepcopy(base_schema['$defs']),
        'required': ['wire_contract', 'scope_id', 'replacements', 'removed_unit_ids', 'additions'],
        'properties': {'wire_contract': {'const': 'CONTEXT_ANALYSIS_DELTA_1'}, 'scope_id': {'const': scope_id},
            'replacements': {'type': 'object', 'additionalProperties': False,
                'properties': replacement_schemas, 'required': list(replacement_schemas)},
            'removed_unit_ids': {'type': 'array', 'uniqueItems': True,
                'items': {'enum': [r['unit_id'] for r in removed]} if removed else False,
                'minItems': len(removed), 'maxItems': len(removed)},
            'additions': {'type': 'array', 'maxItems': sum(a.maximum_count for a in request.additions),
                'items': {'type': 'object', 'additionalProperties': False, 'required': ['section','key','body'],
                    'properties': {'section': {'enum': [a.section for a in request.additions]} if request.additions else False,
                        'key': {'type': ['string','null']}, 'body': {'type':'object'}}}}}}
    return {'scope_id': scope_id, **static, 'delta_schema': schema}


def check_delta_scope(scope, target_context, raw_text):
    """Shape/scope check only; no composition, acceptance or supplier receipt."""
    from finresearch.workflow.analysis.context_analysis import _strict_json
    request = RepairScopeRequest.model_validate(scope['request'])
    static = {k: v for k, v in scope.items() if k not in {'scope_id', 'delta_schema'}}
    if (scope['scope_id'] != 'repair-scope-' + stable_sha256(static)[:40]
            or scope['target_base_context_sha256'] != stable_sha256(target_context)
            or scope['target_base_schema_sha256'] != stable_sha256(target_context['projection']['schema'])):
        raise UnsafeResume('Delta requires its exact original base context and scope')
    if len(raw_text.encode('utf8')) > request.limits.maximum_delta_utf8_bytes:
        raise ValueError('Delta exceeds the frozen response byte cap')
    delta = RepairDelta.model_validate(_strict_json(raw_text))
    if delta.scope_id != scope['scope_id']:
        raise ValueError('Delta uses another frozen repair scope')
    slots = {r['unit_id']: r for r in scope['editable']}
    if set(delta.replacements) != set(slots):
        raise ValueError('Delta must replace exactly the allowed roots; protected roots are not editable')
    removed = {r['unit_id'] for r in scope['removed']}
    if len(set(delta.removed_unit_ids)) != len(delta.removed_unit_ids) or set(delta.removed_unit_ids) != removed:
        raise ValueError('Delta removes roots outside the explicit frozen removal list')
    from finresearch.workflow.choices.context_choices import build_choice_catalog
    catalog = build_choice_catalog(target_context)
    base = {'wire_contract': scope['base_wire_contract'], 'contract_revision': 'unified_quality_1',
        'catalog_sha256': catalog.digest,
        'reviewed_reference_choice_ids': [], 'mutations': [], 'items': [], 'needs': [],
        'need_evaluations': [], 'extra_relations': []}
    shared = scope['base_wire_contract'] == 'CONTEXT_ANALYSIS_CHOICES_2'
    if shared:
        from finresearch.workflow.choices.context_shared_choices import build_fact_catalog
        base.update(source_facts={}, fact_catalog_sha256=build_fact_catalog(target_context).digest)
    def put(section, key, value):
        if section == 'source_facts':
            if key is None or key in base[section]:
                raise ValueError('New shared facts require unique explicit symbols')
            base[section][key] = value
        else:
            base[section].append(value)
    for identifier, body in delta.replacements.items():
        slot = slots[identifier]
        if any(body.get(k) != v for k, v in slot['identity_fields'].items()):
            raise ValueError('Replacement changes the frozen root identity')
        put(slot['section'], slot['target_key'] if slot['section'] == 'source_facts' else None, body)
    allowances = {a.section: a for a in request.additions}
    counts = {}
    protected_symbols = {r['target_key'] for r in scope['protected'] if r['section'] == 'source_facts'}
    for addition in delta.additions:
        counts[addition.section] = counts.get(addition.section, 0) + 1
        allowance = allowances.get(addition.section)
        if allowance is None or counts[addition.section] > allowance.maximum_count:
            raise ValueError('Delta exceeds the explicit new-root scope')
        if addition.section == 'source_facts':
            if addition.key in protected_symbols:
                raise ValueError('New fact cannot overwrite protected content')
        elif addition.key is not None:
            raise ValueError('Array additions do not carry a dictionary symbol')
        put(addition.section, addition.key, addition.body)
    # Parse the native partial wire before inspecting payload/target fields, so
    # a malformed model body remains a shape error rather than AttributeError.
    from finresearch.workflow.choices.context_choice_compiler import validate_choice_shape
    if shared:
        from finresearch.contracts.context_shared_choices import shared_response_model
        validate_choice_shape(base, model=shared_response_model(target_context))
    else:
        validate_choice_shape(base)
    # Relations/evaluations own their explicit target's questions; their native
    # schemas have no answer_item_ids field. Do not force a fictitious field or
    # silently permit them to escape the editable questions.
    defined = [r['target_body'] for r in scope['protected'] if r['section'] == 'mutations']
    defined += [body for key, body in delta.replacements.items() if slots[key]['section'] == 'mutations']
    defined += [a.body for a in delta.additions if a.section == 'mutations']
    needs = [*(r['target_body'] for r in scope['protected'] if r['section'] == 'needs'),
        *(body for key, body in delta.replacements.items() if slots[key]['section'] == 'needs'),
        *(a.body for a in delta.additions if a.section == 'needs')]
    owners = _owner_resolver(target_context, mutations=defined, needs=needs, catalog=catalog)
    for identifier, body in delta.replacements.items():
        section = slots[identifier]['section']
        # KEEP/WITHDRAW fix operation and reference above and have no editable
        # payload. Changing their explanation cannot claim another question.
        if section == 'mutations' and body['operation'] in {'KEEP', 'WITHDRAW'}:
            continue
        actual = owners(section, body)
        if not actual or not actual <= set(scope['editable_item_ids']):
            raise ValueError('Replacement has no valid owner in the editable scope')
    for addition in delta.additions:
        allowance = allowances.get(addition.section)
        actual = owners(addition.section, addition.body)
        if not actual or not actual <= set(allowance.allowed_item_ids):
            raise ValueError('New root has no valid owner in the editable scope')
    return {'contract_revision': 'repair_delta_scope_check_1', 'scope_id': scope['scope_id'],
        'delta_sha256': stable_sha256(delta.model_dump(mode='json')), 'scope_and_shape_passed': True,
        'composition_executed': False, 'full_response_accepted': False, 'execution_allowed': False}


def resource_check(limits, policy, snapshot, task_id, clock, envelope, task_call_limit):
    """Prospective offline bounds; no reserve, writer release or send permission."""
    from finresearch.contracts.context_repair import RepairLimits
    limits = RepairLimits.model_validate(limits)
    errors = []
    if policy.mode != 'OFFLINE_SIMULATED' or snapshot['mode'] != 'OFFLINE_SIMULATED':
        errors.append('OFFLINE_PREPARATION_ONLY')
    if clock['expired'] or clock['remaining_seconds'] <= 0:
        errors.append('ELAPSED_TIME_LIMIT')
    if any(r['state'] == 'UNKNOWN' for r in snapshot['reservations']):
        errors.append('UNKNOWN_EFFECT_REQUIRES_RECONCILIATION')
    if snapshot['pending_validation']:
        errors.append('VALIDATION_PENDING')
    if snapshot['consecutive_failures'] >= policy.maximum_consecutive_failures:
        errors.append('BATCH_FAILURE_LIMIT')
    if any(count >= policy.failure_limits.get(category, policy.maximum_consecutive_failures)
           for category, count in snapshot['failure_categories'].items()):
        errors.append('BATCH_FAILURE_CATEGORY_LIMIT')
    holds = [h for h in snapshot['writer_holds'] if h['task_id'] == task_id and h['state'] == 'ACTIVE']
    if len(holds) != 1 or Decimal(holds[0]['estimate']) <= 0:
        errors.append('WRITER_HOLD_NOT_ACTIVE')
    reserve = policy.role_envelopes['ANALYSIS'].maximum_call_reserve
    maximum_cost = reserve * limits.maximum_new_calls
    if maximum_cost > limits.maximum_simulated_cost:
        errors.append('REPAIR_COST_CAP_TOO_SMALL_FOR_ROLE_MAXIMUM')
    if Decimal(snapshot['committed_total']) + maximum_cost > policy.currency_limit:
        errors.append('BATCH_CURRENCY_LIMIT_WITH_WRITER_PROTECTED')
    if snapshot['committed_calls'] + limits.maximum_new_calls > min(policy.maximum_calls, task_call_limit):
        errors.append('CALL_LIMIT_WITH_WRITER_PROTECTED')
    if limits.maximum_delta_utf8_bytes > envelope['maximum_response_utf8_bytes']:
        errors.append('DELTA_BYTES_EXCEED_ORIGINAL_ENVELOPE')
    if limits.maximum_output_tokens > min(envelope['maximum_output_tokens'], policy.role_envelopes['ANALYSIS'].maximum_output_tokens):
        errors.append('OUTPUT_TOKENS_EXCEED_ORIGINAL_ENVELOPE')
    return {'fits_snapshot': not errors, 'errors': errors, 'maximum_additional_simulated_cost': str(maximum_cost),
        'maximum_additional_calls': limits.maximum_new_calls,
        'writer_hold_retained': len(holds) == 1, 'send_permission': False}


def _observe(pipeline, identity):
    pipeline._check_profile()
    pipeline.session._check_inputs()
    if pipeline.batch.policy.mode != 'OFFLINE_SIMULATED' or (pipeline.directory / 'provider').exists():
        raise UnsafeResume('This scope preparer cannot retrofit a supplier or LIVE authority')
    pending = pipeline.status().get('pending')
    if pending is None or pending['identity'] != identity or identity['role'] != 'ANALYSIS':
        raise UnsafeResume('Repair requires the actual pending base analysis identity')
    work = pipeline.session.store.work(identity['work_item_id'])
    if (work['receipt'] is not None or pipeline._response(identity) is not None
            or pipeline.session.batch_calls._binding(identity['work_item_id']) is not None):
        raise UnsafeResume('Repair preparation must precede any base response or managed call binding')
    pipeline.session.research_control.check_time()
    observed_at = time.time()
    clock = {**pipeline.session.research_control.time_snapshot(), 'observed_at': observed_at}
    return pipeline.batch.snapshot(), clock


def _sources(proof, source_session, source_assembler, target):
    from finresearch.contracts.context_reuse import CandidateReuseRequest
    request = CandidateReuseRequest.model_validate(proof['request'])
    return _stored(request, source_session, source_assembler, target.session, target.assembler)


def freeze_scope(request, *, source_session, source_assembler, target):
    """Store once before any managed base call. The sender is still unbound."""
    request = RepairScopeRequest.model_validate(request)
    with task_lock(target.directory / 'interface.lock'):
        target.session._check_inputs()
        pending = target.status().get('pending')
        if pending is None:
            raise UnsafeResume('Repair requires an active pending base request')
        _observe(target, pending['identity'])
        stored = _authority(target, pending['identity']['packet_sha256'])
        if stored is not None and json.loads(stored[0])['scope']['request'] != request.model_dump(mode='json'):
            raise UnsafeResume('An existing base repair scope cannot change, expand or reset')
    proof = load_reuse(target.session, target.assembler, request.reuse_proof_id,
        source_session=source_session, source_assembler=source_assembler)
    candidate, _, _, context = _sources(proof, source_session, source_assembler, target)
    scope = build_scope(request, candidate, proof, context)
    path = target.session.directory / 'analysis_repair_scopes' / (scope['target_base_identity']['packet_sha256'] + '.json')
    with task_lock(target.directory / 'interface.lock'):
        snapshot, clock = _observe(target, scope['target_base_identity'])
        packet = scope['target_base_identity']['packet_sha256']
        stored = _authority(target, packet)
        if stored is not None:
            previous = json.loads(stored[0])
            if stable_sha256(previous) != stored[1]:
                raise UnsafeResume('Original repair scope database authority changed')
            if previous['scope'] != json.loads(encoded(scope)):
                raise UnsafeResume('An existing base repair scope cannot change, expand or reset')
            check = _preflight_record(previous, target, snapshot, clock)
            if not check['fits_snapshot']:
                raise UnsafeResume('Frozen scope resource boundary no longer holds: ' + ','.join(check['errors']))
            atomic_artifact(path, encoded(previous))
            return previous
        if path.exists():
            raise UnsafeResume('Unbound repair scope export cannot initialize database authority')
        check = resource_check(request.limits, target.batch.policy, snapshot,
            target.session.store.task()['manifest']['task_id'], clock, target.envelope, target.limits.maximum_total_model_calls)
        if not check['fits_snapshot']:
            raise UnsafeResume('Repair scope resource preflight refused: ' + ','.join(check['errors']))
        now = clock['observed_at']
        record = {'contract_revision': 'context_repair_freeze_1', 'scope': scope,
            'batch_policy_sha256': target.batch.policy_sha256, 'batch_snapshot': snapshot,
            'time_snapshot': clock, 'frozen_at': now,
            'expires_at': now + min(request.limits.maximum_valid_seconds, clock['remaining_seconds']),
            'resource_check': check, 'base_call_not_started_at_freeze': True,
            'actual_sender_contract_bound': False, 'execution_allowed': False,
            'composition_executed': False, 'formal_acceptance_granted': False}
        record = {'freeze_id': 'repair-freeze-' + stable_sha256(record)[:40], **record}
        with target.session.store.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS repair_scope_binding (packet_sha256 TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
            conn.execute('INSERT INTO repair_scope_binding VALUES(?,?,?)', (packet, encoded(record), stable_sha256(record)))
        atomic_artifact(path, encoded(record))
    return json.loads(encoded(record))


def _preflight_record(record, target, snapshot, clock):
    request = RepairScopeRequest.model_validate(record['scope']['request'])
    check = resource_check(request.limits, target.batch.policy, snapshot,
        target.session.store.task()['manifest']['task_id'], clock, target.envelope, target.limits.maximum_total_model_calls)
    if time.time() >= record['expires_at']:
        check['errors'].append('REPAIR_SCOPE_EXPIRED')
    if snapshot != record['batch_snapshot']:
        check['errors'].append('REPAIR_RESOURCE_SNAPSHOT_CHANGED')
    check['fits_snapshot'] = not check['errors']
    check.update(actual_sender_contract_bound=False, execution_allowed=False)
    return check


def _authority(target, packet_sha256):
    with target.session.store.transaction() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repair_scope_binding'").fetchone()
        return conn.execute('SELECT payload,digest FROM repair_scope_binding WHERE packet_sha256=?', (packet_sha256,)).fetchone() if exists else None


def _scope_record(target, packet_sha256):
    if len(packet_sha256) != 64 or any(c not in '0123456789abcdef' for c in packet_sha256):
        raise ValueError('Invalid repair base packet identity')
    path = target.session.directory / 'analysis_repair_scopes' / (packet_sha256 + '.json')
    record = json.loads(path.read_text('utf8'))
    stored = _authority(target, packet_sha256)
    if stored is None or stored[1] != stable_sha256(record) or json.loads(stored[0]) != record:
        raise UnsafeResume('Repair scope export differs from original database authority')
    content = {k: v for k, v in record.items() if k != 'freeze_id'}
    if (record['freeze_id'] != 'repair-freeze-' + stable_sha256(content)[:40]
            or record['scope']['target_base_identity']['packet_sha256'] != packet_sha256
            or record['batch_policy_sha256'] != target.batch.policy_sha256):
        raise UnsafeResume('Frozen repair preparation identity changed')
    return record


def load_scope(target, packet_sha256, *, source_session, source_assembler):
    """Immutable scope read even after cancellation, never a fresh send grant."""
    record = _scope_record(target, packet_sha256)
    proof = load_reuse(target.session, target.assembler, record['scope']['request']['reuse_proof_id'],
        source_session=source_session, source_assembler=source_assembler)
    candidate, _, _, context = _sources(proof, source_session, source_assembler, target)
    if json.loads(encoded(build_scope(record['scope']['request'], candidate, proof, context))) != record['scope']:
        raise UnsafeResume('Frozen repair preparation differs from original source/target reconstruction')
    return record


def preflight_scope(target, packet_sha256, *, source_session, source_assembler):
    # Active/call/clock guards run before expensive source replay. Loading an
    # old freeze is a read; it must never reset its deadline or resource cap.
    target.session._check_inputs()
    pending = target.status().get('pending')
    if pending is None:
        raise UnsafeResume('No current managed base request for this repair scope')
    identity, _ = target.session.read_packet_artifact(pending['identity']['work_item_id'])
    if identity.packet_sha256 != packet_sha256:
        raise UnsafeResume('Repair base identity changed')
    with task_lock(target.directory / 'interface.lock'):
        snapshot, clock = _observe(target, identity.model_dump(mode='json'))
        metadata = _scope_record(target, packet_sha256)
        check = _preflight_record(metadata, target, snapshot, clock)
        if not check['fits_snapshot']:
            return {**check, 'source_replay_performed': False}
    record = load_scope(target, packet_sha256, source_session=source_session, source_assembler=source_assembler)
    with task_lock(target.directory / 'interface.lock'):
        snapshot, clock = _observe(target, identity.model_dump(mode='json'))
        return {**_preflight_record(record, target, snapshot, clock), 'source_replay_performed': True}
