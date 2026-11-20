"""Snapshot-only shared resource scenarios; never a research/send decision.

All costs use the same effective wire/output bounds as the sender. An affordable
scenario cannot prove evidence sufficiency, completion, or future availability.
"""
from decimal import Decimal

from .role_envelope import ROLES


def member_occupancy(snapshot, member_id):
    rows = [r for r in snapshot['reservations'] if r['task_id'] == member_id and r['state'] != 'RELEASED']
    holds = [h for h in snapshot['writer_holds'] if h['task_id'] == member_id and h['state'] == 'ACTIVE']
    cost = sum((Decimal(r['cost'] if r['cost'] is not None else r['estimate']) for r in rows), Decimal(0))
    held = sum((Decimal(h['estimate']) for h in holds), Decimal(0))
    return {'committed_total': str(cost + held), 'committed_calls': len(rows) + len(holds),
            'writer_reserved_cost': str(held), 'writer_reserved_calls': len(holds)}


def resource_scenario(policy, member, snapshot, bounds, schedule, *, task_call_limit,
                      request=None, role=None, call_id=None):
    """Test an explicit prospective schedule at role maxima (one actual request).

    A single scheduled writer replaces its own ACTIVE hold. Other members'
    holds and all uncertain reservations retain their original occupancy.
    """
    if (set(schedule) != set(ROLES) or any(type(v) is not int or v < 0 for v in schedule.values())
            or schedule['WRITER'] > 1 or type(task_call_limit) is not int or task_call_limit < 1):
        raise ValueError('Explicit nonnegative role schedule and task cap required')
    if request is not None and (role not in ROLES or schedule[role] < 1):
        raise ValueError('Actual request must occupy a scheduled role')
    own = member_occupancy(snapshot, member.member_id)
    errors = [r + ':' + e for r in ROLES for e in bounds[r]['errors']]
    additional_cost = sum((Decimal(bounds[r]['effective_peak_call_reserve']) * schedule[r] for r in ROLES), Decimal(0))
    additional_calls = sum(schedule.values())
    active_hold = own['writer_reserved_calls'] == 1
    if schedule['WRITER'] and active_hold:
        additional_cost -= Decimal(own['writer_reserved_cost'])
        additional_calls -= 1
        if Decimal(bounds['WRITER']['effective_peak_call_reserve']) > Decimal(own['writer_reserved_cost']):
            errors.append('BATCH_WRITER_RESERVE_INSUFFICIENT')
    existing = next((r for r in snapshot['reservations'] if r['call_id'] == call_id), None)
    if request is not None:
        errors.extend(request['errors'])
        maximum = Decimal(bounds[role]['effective_peak_call_reserve'])
        actual = Decimal(request['reservation_upper_bound'])
        if actual > maximum:
            errors.append('REQUEST_RESERVE_EXCEEDS_EFFECTIVE_ROLE_MAXIMUM')
        additional_cost += actual - maximum
        if existing is not None:
            if existing['task_id'] != member.member_id or existing['state'] != 'RESERVED':
                errors.append('SEND_ALREADY_CLAIMED_OR_CLOSED')
            # Matching original RESERVED is already charged to the snapshot.
            # The provider still verifies identity/estimate before adopting it.
            if existing['state'] != 'RELEASED':
                additional_cost -= Decimal(existing['cost'] if existing['cost'] is not None else existing['estimate'])
                additional_calls -= 1
    hold = next((h for h in snapshot['writer_holds'] if h['task_id'] == member.member_id), None)
    if hold is None or (hold['state'] != 'ACTIVE' and not (request is not None and role == 'WRITER'
            and existing is not None and hold['state'] == 'CLAIMED' and hold['call_id'] == call_id)):
        errors.append('BATCH_WRITER_HOLD_NOT_ACTIVE')
    if snapshot['pending_validation']:
        errors.append('BATCH_VALIDATION_PENDING')
    if snapshot['consecutive_failures'] >= policy.maximum_consecutive_failures:
        errors.append('BATCH_FAILURE_LIMIT')
    for category, count in snapshot['failure_categories'].items():
        if count >= policy.failure_limits.get(category, policy.maximum_consecutive_failures):
            errors.append('BATCH_FAILURE_CATEGORY:' + category)
    projected_batch = Decimal(snapshot['committed_total']) + additional_cost
    projected_member = Decimal(own['committed_total']) + additional_cost
    batch_calls = snapshot['committed_calls'] + additional_calls
    member_calls = own['committed_calls'] + additional_calls
    if projected_batch > policy.currency_limit:
        errors.append('BATCH_CURRENCY_LIMIT')
    if batch_calls > policy.maximum_calls:
        errors.append('BATCH_CALL_LIMIT')
    if projected_member > member.currency_limit:
        errors.append('MEMBER_CURRENCY_LIMIT')
    if member_calls > member.maximum_calls:
        errors.append('MEMBER_CALL_LIMIT')
    if member_calls > task_call_limit:
        errors.append('TASK_MODEL_CALL_LIMIT')
    return {'schedule': schedule, 'member_occupancy': own, 'additional_cost_upper_bound': str(additional_cost),
            'additional_reserved_calls': additional_calls,
            'projected_batch_cost_upper_bound': str(projected_batch),
            'projected_member_cost_upper_bound': str(projected_member),
            'projected_batch_committed_calls': batch_calls, 'projected_member_committed_calls': member_calls,
            'errors': list(dict.fromkeys(errors)), 'fits_snapshot': not errors,
            'provider_usage': None, 'send_permission': False,
            'semantics': 'PROSPECTIVE_CONSERVATIVE_SCENARIO_NOT_COMPLETION_OR_FUTURE_AVAILABILITY_GUARANTEE'}
