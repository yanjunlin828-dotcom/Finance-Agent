"""Freeze an explicit writer repair before its original, uncalled writer slot.

The original task owns this preparation row. It is not a new author freeze,
request, budget, receipt or acceptance authority. No transport is invoked.
"""
from decimal import Decimal
import json
import re
import time

from finresearch.contracts.context_writer_repair import WriterRepairRequest
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.experiment_budget import BatchLimit
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.local_paths import comparison_path
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.writing.context_writer_candidates import load_candidate
from finresearch.workflow.writing.context_writer_repair import build_scope, build_request
from finresearch.workflow.orchestration.session_executor import atomic_artifact


def resource_check(target, limits, snapshot, task_budget, clock):
    """Prospective original offline slot, without double-counting its hold."""
    errors = []
    policy = target.batch.policy
    if policy.mode != 'OFFLINE_SIMULATED' or snapshot['mode'] != 'OFFLINE_SIMULATED' or target.session.runtime.live_enabled:
        errors.append('OFFLINE_WRITER_REPAIR_ONLY')
    try:
        target.batch._can_send(snapshot)
    except BatchLimit as exc:
        errors.append(str(exc))
    if any(r['state'] in {'UNKNOWN', 'SEND_INTENT'} for r in snapshot['reservations']):
        errors.append('UNRESOLVED_EFFECT_REQUIRES_RECONCILIATION')
    if clock['expired'] or clock['remaining_seconds'] <= 0:
        errors.append('ELAPSED_TIME_LIMIT')
    task_id = target.session.store.task()['manifest']['task_id']
    holds = [h for h in snapshot['writer_holds'] if h['task_id'] == task_id and h['state'] == 'ACTIVE']
    has_slot = len(holds) == 1
    credit = Decimal(holds[0]['estimate']) if len(holds) == 1 else Decimal(0)
    if not has_slot or credit < 0: errors.append('ORIGINAL_WRITER_HOLD_NOT_ACTIVE')
    # Offline fixture costs are fixed in the original LoopLimits. This is not
    # an estimate for a supplier, nor the role envelope's hypothetical maximum.
    reserve = max(target.limits.estimated_cost_per_call, target.limits.simulated_actual_cost_per_call)
    role = policy.role_envelopes.get('WRITER')
    if role is None or reserve > role.maximum_call_reserve or reserve > target.limits.writer_reserved_cost or reserve > credit:
        errors.append('ORIGINAL_WRITER_RESERVE_INSUFFICIENT')
    if reserve > limits.maximum_simulated_cost: errors.append('WRITER_REPAIR_COST_CAP')
    if Decimal(snapshot['committed_total']) - credit + reserve > policy.currency_limit:
        errors.append('BATCH_CURRENCY_LIMIT')
    if snapshot['committed_calls'] - int(has_slot) + 1 > policy.maximum_calls:
        errors.append('BATCH_CALL_LIMIT')
    if task_budget['pending']: errors.append('TASK_PENDING_EFFECT')
    if (task_budget['total_calls'] + 1 > target.limits.maximum_total_model_calls
            or task_budget['calls_by_probe'].get('offline_writer', 0)):
        errors.append('ORIGINAL_WRITER_CALL_UNAVAILABLE')
    if Decimal(task_budget['reserved_cost']) + reserve > target.limits.simulated_currency_limit:
        errors.append('TASK_CURRENCY_LIMIT')
    if limits.maximum_delta_utf8_bytes > target.envelope['maximum_response_utf8_bytes']:
        errors.append('AUTHOR_DELTA_BYTES_EXCEED_ORIGINAL_ENVELOPE')
    if role is None or limits.maximum_output_tokens > min(role.maximum_output_tokens, target.envelope['maximum_output_tokens']):
        errors.append('AUTHOR_OUTPUT_EXCEEDS_ORIGINAL_ENVELOPE')
    return {'fits_snapshot': not errors, 'errors': errors, 'prospective_simulated_cost': str(reserve),
        'writer_hold_credit': str(credit), 'additional_batch_slots': 1 - int(has_slot),
        'send_permission': False}


def check_request(target, compiled):
    """Check the actual complete wire against the original batch role cap."""
    role = target.batch.policy.role_envelopes.get('WRITER')
    size = len(encoded(compiled['messages']).encode('utf8'))
    if size != compiled['measurement']['context_utf8_bytes']:
        raise UnsafeResume('Author compiled request measurement changed')
    if role is None or size > role.maximum_wire_utf8_bytes:
        raise UnsafeResume('Author repair wire exceeds its original batch role envelope')
    return {'wire_utf8_bytes': size, 'maximum_role_wire_utf8_bytes': role.maximum_wire_utf8_bytes,
        'fits_original_role': True, 'send_permission': False}


def _observe(target, identity):
    target._check_profile()
    target.session._check_inputs()
    target.session.store.check_cancelled()
    if target.session.runtime.live_enabled or (target.directory / 'provider').exists():
        raise UnsafeResume('Author preparation cannot retrofit a supplier or old LIVE grant')
    pending = target.status().get('pending')
    if pending is None or pending['identity'] != identity or identity['role'] != 'WRITER':
        raise UnsafeResume('Author repair requires its actual pending base WRITER')
    work = identity['work_item_id']
    if (target.session.store.work(work)['receipt'] is not None or target._response(identity) is not None
            or target.session.batch_calls._binding(work) is not None):
        raise UnsafeResume('Author preparation must precede any base response or managed call')
    if target.author.ledger.get('freeze') != identity:
        raise UnsafeResume('Author preparation requires the original sole author freeze')
    target.session.research_control.check_time()
    return (target.batch.snapshot(), target.session.research_control.budget.snapshot(),
        {**target.session.research_control.time_snapshot(), 'observed_at': time.time()})


def _authority(target, packet):
    with target.session.store.transaction() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='writer_repair_scope_binding'").fetchone()
        return conn.execute('SELECT payload,digest FROM writer_repair_scope_binding WHERE packet_sha256=?', (packet,)).fetchone() if exists else None


def _read(target, packet):
    if not re.fullmatch('[0-9a-f]{64}', packet): raise ValueError('Invalid original writer packet digest')
    path = target.session.directory / 'writer_repair_scopes' / (packet + '.json')
    record = json.loads(path.read_text('utf8'))
    row = _authority(target, packet)
    if row is None or row[1] != stable_sha256(record) or json.loads(row[0]) != record:
        raise UnsafeResume('Author scope export differs from original database authority')
    if record['freeze_id'] != 'writer-freeze-' + stable_sha256({k: v for k, v in record.items() if k != 'freeze_id'})[:40]:
        raise UnsafeResume('Original author scope preparation changed')
    return record


def _sources(request, source, target):
    candidate, _ = load_candidate(source.session, source, request.source_candidate_id)
    source_prepared = source.load()
    receipt = source.session.store.work(source_prepared.identity.work_item_id)['receipt']
    return candidate, source_prepared, receipt, target.author.load()


def _source_binding(source):
    return {'directory': str(comparison_path(source.session.directory)).casefold(),
        'manifest_sha256': stable_sha256(source.session.store.task()['manifest'])}


def _preflight(record, target, snapshot, task_budget, clock):
    request = WriterRepairRequest.model_validate(record['scope']['request'])
    result = resource_check(target, request.limits, snapshot, task_budget, clock)
    if time.time() >= record['expires_at']: result['errors'].append('AUTHOR_SCOPE_EXPIRED')
    if (snapshot != record['batch_snapshot'] or task_budget != record['task_budget_snapshot']
            or target.batch.policy_sha256 != record['batch_policy_sha256']):
        result['errors'].append('AUTHOR_FROZEN_RESOURCES_CHANGED')
    result['fits_snapshot'] = not result['errors']
    return result


def freeze_scope(request, *, source, target):
    request = WriterRepairRequest.model_validate(request)
    identity = request.target_identity.model_dump(mode='json')
    packet = request.target_identity.packet_sha256
    with task_lock(target.directory / 'interface.lock'):
        snapshot, task_budget, clock = _observe(target, identity)
        check = resource_check(target, request.limits, snapshot, task_budget, clock)
        if not check['fits_snapshot']:
            raise UnsafeResume('Author preparation resource preflight refused: ' + ','.join(check['errors']))
        old = _authority(target, packet)
        if old is not None and json.loads(old[0])['scope']['request'] != request.model_dump(mode='json'):
            raise UnsafeResume('Original author scope cannot widen or reset')
    candidate, prepared, receipt, actual_target = _sources(request, source, target)
    scope = build_scope(request, candidate, prepared, receipt, actual_target)
    compiled = build_request(scope, candidate, prepared, receipt, actual_target)
    request_check = check_request(target, compiled)
    source_binding = _source_binding(source)
    path = target.session.directory / 'writer_repair_scopes' / (packet + '.json')
    with task_lock(target.directory / 'interface.lock'):
        snapshot, task_budget, clock = _observe(target, identity)
        old = _authority(target, packet)
        if old is not None:
            previous = json.loads(old[0])
            if (old[1] != stable_sha256(previous) or previous['scope'] != scope
                    or previous['compiled_request'] != compiled or previous['source'] != source_binding):
                raise UnsafeResume('Original author scope/source/compiled input changed')
            check = _preflight(previous, target, snapshot, task_budget, clock)
            if not check['fits_snapshot']: raise UnsafeResume('Original author resources no longer hold: ' + ','.join(check['errors']))
            atomic_artifact(path, encoded(previous))
            return previous
        if path.exists(): raise UnsafeResume('An unbound author export cannot initialize authority')
        check = resource_check(target, request.limits, snapshot, task_budget, clock)
        if not check['fits_snapshot']: raise UnsafeResume('Author resources changed during preparation')
        record = {'contract_revision': 'writer-scope-freeze-1', 'scope': scope, 'compiled_request': compiled,
            'request_resource_check': request_check,
            'source': source_binding, 'batch_policy_sha256': target.batch.policy_sha256,
            'batch_snapshot': snapshot, 'task_budget_snapshot': task_budget, 'time_snapshot': clock,
            'frozen_at': clock['observed_at'],
            'expires_at': clock['observed_at'] + min(request.limits.maximum_valid_seconds, clock['remaining_seconds']),
            'resource_check': check, 'request_registered': False, 'execution_allowed': False, 'formal_acceptance_granted': False}
        record = {'freeze_id': 'writer-freeze-' + stable_sha256(record)[:40], **record}
        with target.session.store.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS writer_repair_scope_binding (packet_sha256 TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
            conn.execute('INSERT INTO writer_repair_scope_binding VALUES(?,?,?)', (packet, encoded(record), stable_sha256(record)))
        atomic_artifact(path, encoded(record))
    return json.loads(encoded(record))


def load_scope(target, packet, *, source):
    record = _read(target, packet)
    request = WriterRepairRequest.model_validate(record['scope']['request'])
    candidate, prepared, receipt, actual_target = _sources(request, source, target)
    if (_source_binding(source) != record['source']
            or build_scope(request, candidate, prepared, receipt, actual_target) != record['scope']
            or build_request(record['scope'], candidate, prepared, receipt, actual_target) != record['compiled_request']
            or check_request(target, record['compiled_request']) != record['request_resource_check']):
        raise UnsafeResume('Author scope differs from original source/target reconstruction')
    return record


def preflight_scope(target, packet, *, source):
    record = _read(target, packet)
    with task_lock(target.directory / 'interface.lock'):
        values = _observe(target, record['scope']['target_identity'])
        result = _preflight(record, target, *values)
        if not result['fits_snapshot']: return {**result, 'source_replay_performed': False}
    checked = load_scope(target, packet, source=source)
    with task_lock(target.directory / 'interface.lock'):
        return {**_preflight(checked, target, *_observe(target, record['scope']['target_identity'])), 'source_replay_performed': True}
