"""Public, credential-free role/request preflight from frozen local limits.

Wire bytes bound input tokens conservatively; they are not tokenizer counts.
No new amount/token threshold, supplier metadata or authorization is inferred.
"""
from decimal import Decimal, ROUND_FLOOR
import hashlib

from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded

ROLES = ('PLANNER', 'ANALYSIS', 'WRITER')
MILLION = Decimal(1000000)


def converged_output_config(config, policy):
    """Explicit candidate only; never mutate runtime or silently clamp sends.

    Uses the user's existing role ceilings. The changed runtime/model digest
    must be explicitly admitted by a new frozen batch before execution.
    """
    if set(policy.role_envelopes) != set(ROLES):
        raise ValueError('All three role envelopes are required for a full-task config')
    from finresearch.contracts.live_v2 import LiveModelConfig
    raw = config.model_dump(mode='json')
    raw['maximum_output_tokens'] = {r: min(config.maximum_output_tokens[r],
        policy.role_envelopes[r].maximum_output_tokens) for r in ROLES}
    return LiveModelConfig.model_validate(raw)


def role_bounds(config, envelope, role, *, writer_reserved_cost=None):
    output = config.maximum_output_tokens[role]
    cap = min(config.maximum_wire_utf8_bytes, envelope.maximum_wire_utf8_bytes)
    reserve = envelope.maximum_call_reserve
    if role == 'WRITER' and writer_reserved_cost is not None:
        reserve = min(reserve, writer_reserved_cost)
    output_cost = Decimal(output) * config.output_usd_per_million_tokens / MILLION
    errors = []
    if output > envelope.maximum_output_tokens:
        errors.append('CONFIGURED_OUTPUT_EXCEEDS_ROLE_ENVELOPE')
    if output_cost > reserve:
        errors.append('OUTPUT_ALONE_EXCEEDS_CALL_RESERVE')
        cap = 0
    elif config.input_usd_per_million_tokens > 0:
        affordable = ((reserve - output_cost) * MILLION / config.input_usd_per_million_tokens).to_integral_value(rounding=ROUND_FLOOR)
        cap = min(cap, int(affordable))
    from .live_v2 import request_body
    wrapper = len(encoded(request_body(config, role, ())).encode('utf-8'))
    if cap < wrapper:
        errors.append('ROLE_ENVELOPE_CANNOT_FIT_API_WRAPPER')
    peak = (Decimal(cap) * config.input_usd_per_million_tokens / MILLION) + output_cost
    return {'role': role, 'configured_maximum_wire_utf8_bytes': config.maximum_wire_utf8_bytes,
        'authorized_maximum_wire_utf8_bytes': envelope.maximum_wire_utf8_bytes,
        'effective_maximum_wire_utf8_bytes': cap,
        'api_wrapper_utf8_bytes_excluding_messages_array': wrapper - 2,
        'effective_maximum_messages_utf8_bytes': max(0, cap - (wrapper - 2)),
        'configured_maximum_output_tokens': output, 'authorized_maximum_output_tokens': envelope.maximum_output_tokens,
        'maximum_call_reserve': str(reserve), 'effective_peak_call_reserve': str(peak),
        'output_reserve': str(output_cost), 'errors': errors,
        'output_policy': 'EXPLICIT_CONFIG_UNCHANGED_NO_SILENT_CLAMP',
        'input_measurement': 'WIRE_BYTES_CONSERVATIVE_TOKEN_UPPER_BOUND_NOT_TOKENIZER'}


def request_measurement(config, role, messages, bounds):
    from .live_v2 import request_body
    wire = encoded(request_body(config, role, messages)).encode('utf-8')
    estimate = (Decimal(len(wire)) * config.input_usd_per_million_tokens +
                Decimal(config.maximum_output_tokens[role]) * config.output_usd_per_million_tokens) / MILLION
    errors = list(bounds['errors'])
    if len(wire) > bounds['effective_maximum_wire_utf8_bytes']:
        errors.append('REQUEST_EXCEEDS_EFFECTIVE_ROLE_ENVELOPE')
    return {'wire_sha256': hashlib.sha256(wire).hexdigest(),
        'messages_sha256': stable_sha256(messages), 'wire_utf8_bytes': len(wire),
        'context_utf8_bytes': len(encoded(messages).encode('utf-8')),
        'message_utf8_bytes': [len(encoded(m).encode('utf-8')) for m in messages],
        'maximum_output_tokens': config.maximum_output_tokens[role],
        'input_token_upper_bound_from_wire_bytes': len(wire), 'input_tokens_estimate': None,
        'reservation_upper_bound': str(estimate), 'provider_usage': None,
        'errors': errors, 'fits': not errors}


def preflight(config, policy, limits, *, company_count, task_calls_used=0, batch_snapshot=None,
              messages=None, role=None):
    if type(company_count) is not int or company_count < 1 or type(task_calls_used) is not int or task_calls_used < 0:
        raise ValueError('Explicit company/call counts required')
    roles, errors = {}, []
    for name in ROLES:
        envelope = policy.role_envelopes.get(name)
        if envelope is None:
            errors.append(name + ':MISSING_ROLE_ENVELOPE')
            continue
        bounds = role_bounds(config, envelope, name, writer_reserved_cost=limits.writer_reserved_cost)
        roles[name] = bounds
        errors.extend(name + ':' + error for error in bounds['errors'])
    remaining = max(0, limits.maximum_total_model_calls - task_calls_used)
    peak = max((Decimal(r['effective_peak_call_reserve']) for r in roles.values()), default=Decimal(0))
    # A deliberately loose bound: any remaining slot at the largest role peak.
    # The schedule and batch may stop earlier; this never promises completion.
    upper = peak * remaining
    snapshot = batch_snapshot
    batch = None if snapshot is None else {
        'calls_remaining_after_reservations': max(0, policy.maximum_calls - snapshot['committed_calls']),
        'currency_remaining_after_reservations': str(max(Decimal(0), policy.currency_limit - Decimal(snapshot['committed_total']))),
        'writer_reserved_calls': snapshot['writer_reserved_calls'],
        'writer_reserved_cost': snapshot['writer_reserved_cost'],
        'pending_validation': snapshot['pending_validation'], 'consecutive_failures': snapshot['consecutive_failures'],
        'snapshot_semantics': 'AS_OF_PREFLIGHT_SHARED_BATCH_MAY_CHANGE_NOT_SEND_PERMISSION'}
    result = {'schema_version': 1, 'purpose': 'ROLE_CONFIGURATION_AND_MESSAGE_PREFLIGHT_NOT_AUTHORIZATION',
        'config_sha256': stable_sha256(config.model_dump(mode='json')),
        'batch_policy_sha256': stable_sha256(policy.model_dump(mode='json')),
        'roles': roles, 'errors': errors, 'configuration_compatible': not errors,
        'task_calls_used': task_calls_used, 'task_calls_remaining': remaining,
        'structural_schedule': {'PLANNER': 1, 'ANALYSIS': company_count * 4, 'WRITER': 1,
            'semantics': 'ONE_PLANNER_PLUS_INITIAL_AND_THREE_RECHECKS_PER_COMPANY_PLUS_WRITER_TASK_CAP_STILL_APPLIES'},
        'remaining_calls_reserve_upper_bound': str(upper),
        'remaining_cost_semantics': 'LOOSE_STATIC_UPPER_BOUND_NOT_REQUIRED_AMOUNT_OR_EXPECTED_BILL',
        'batch': batch, 'request': None, 'provider_usage': None, 'semantic_certification': False}
    result['readiness_scope'] = 'CONFIG_AND_REQUEST_ONLY_BATCH_STATE_INFORMATIONAL_NOT_SEND_PERMISSION'
    if messages is not None:
        if role not in roles:
            raise ValueError('Requested role is not configured')
        result['request'] = request_measurement(config, role, messages, roles[role])
    result['ready'] = result['configuration_compatible'] and (result['request'] is None or result['request']['fits'])
    return result
