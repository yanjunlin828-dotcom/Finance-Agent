"""Coordinate one explicitly authorized seven-question subscription run."""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal

from finresearch.contracts.context_requirements import ParentRequirementProfile
from finresearch.contracts.context_shared_choices import WIRE
from finresearch.contracts.metrics import stable_sha256
from finresearch.interface.http import run_path
from finresearch.storage.session_store import task_lock
from finresearch.workflow.orchestration.context_profiles import REVIEWED_CONTEXT_PROFILE
from integrations.chatgpt_subscription.account import AccountStore
from integrations.chatgpt_subscription.contracts import digest
from integrations.chatgpt_subscription.provider import ChatGPTSubscriptionProvider

from .archive import read

ACCOUNT = 'main'
MODEL = 'gpt-6.2-sol'
REASONING_EFFORT = 'medium'
MAXIMUM_CALLS = 4
MAXIMUM_SECONDS = 3600
REFERENCE_LIMIT_USD = Decimal('1')
PROVIDER_CONFIG = 'configs/providers/chatgpt_subscription_sol_62.json'


def subscription_settings():
    return {'model': MODEL, 'reasoningEffort': REASONING_EFFORT,
            'maximumCalls': MAXIMUM_CALLS, 'maximumElapsedSeconds': MAXIMUM_SECONDS,
            'referenceUsd': str(REFERENCE_LIMIT_USD), 'referencePriceDate': '2026-11-18'}


def preset(root):
    return read(root / 'examples/context_pipeline/original_seven_case.json')


def reference_cost(usage):
    """Use the 2026-11-18 Sol Standard API reference, with uncached input rates."""
    total = Decimal(0)
    for entry in usage:
        if not entry or any(type(entry.get(k)) is not int or entry[k] < 0
                            for k in ('input_tokens', 'output_tokens', 'total_tokens')):
            return None
        if entry['input_tokens'] + entry['output_tokens'] != entry['total_tokens']:
            return None
        long_context = entry['input_tokens'] > 272_000
        total += Decimal(entry['input_tokens']) * Decimal('0.000002') * (2 if long_context else 1)
        total += Decimal(entry['output_tokens']) * Decimal('0.000010') * (Decimal('1.5') if long_context else 1)
    return total


def item_key(item):
    spans = tuple((part['start'], part['end'], part['text']) for part in item['question_spans'])
    return spans, tuple(item['company_ids']), item['mandatory'], item['answer_mode']


def match_review(root, design, state):
    candidate = state.get('candidate_spec')
    if not candidate or candidate['scope'] != design['request']['explicit_scope']:
        return None
    standards = read(root / 'examples/context_pipeline/naura_core_requirements.json')
    originals = design['original_items']
    if len(originals) != len(standards):
        raise ValueError('REVIEWED_STANDARD_COUNT_CHANGED')
    reference = {item_key(item): value for item, value in zip(originals, standards, strict=True)}
    items = candidate['answer_items']
    if len(items) != len(reference) or {item_key(item) for item in items} != reference.keys():
        return None
    grouped = defaultdict(set)
    mapping, declarations = [], []
    company = design['request']['explicit_scope']['companies'][0]
    for item in items:
        standard = reference[item_key(item)]
        if standard['company_id'] != company:
            return None
        declaration = deepcopy(standard)
        declaration['item_id'] = item['item_id']
        declarations.append(declaration)
        grouped[item['parent_requirement_id']].update(declaration['required_calculation_slots'])
        mapping.append((item['item_id'], standard['item_id'], item['question_spans']))
    profiles = [ParentRequirementProfile(company_id=company, requirement_id=parent,
        spec_sha256=stable_sha256(candidate), template='CASH_MATCHING' if slots else 'DISCLOSURE_CONTEXT',
        confirmed=True, authority='DEVELOPMENT_REVIEW',
        review_basis_sha256=stable_sha256({'mapping': mapping, 'slots': sorted(slots), 'standards': standards}),
        explanation='匹配已审阅原七问和期间。沿用原证据范围、比较口径、采购两期金额及写作事实。').model_dump(mode='json')
        for parent, slots in sorted(grouped.items())]
    return profiles, company, declarations


def run_subscription(root, job, cancelled, *, fixture_catalog=None, fixture_sender=None, progress=None):
    name = job['id']
    design = preset(root)
    grant = job.get('grant', {})
    standards = read(root / 'examples/context_pipeline/naura_core_requirements.json')
    if (job.get('mode') != 'subscription' or grant.get('presetSha256') != stable_sha256(design)
            or grant.get('standardsSha256') != stable_sha256(standards)
            or any(grant.get(key) != value for key, value in subscription_settings().items())
            or grant.get('scope') != design['request']['explicit_scope']):
        raise ValueError('SUBSCRIPTION_GRANT_PRESET_MISMATCH')
    request = design['request'] | {'request_id': name}
    envelope = deepcopy(design['envelope'])
    envelope['limits'].update(maximum_total_model_calls=MAXIMUM_CALLS, maximum_elapsed_seconds=MAXIMUM_SECONDS)
    config = read(root / PROVIDER_CONFIG)
    if config['model'] != MODEL or config['reasoning_effort'] != REASONING_EFFORT:
        raise ValueError('SUBSCRIPTION_PRESET_CHANGED')
    if fixture_catalog is None and fixture_sender is None:
        catalog = AccountStore().cached_models(ACCOUNT)
        mode = 'CHATGPT_SUBSCRIPTION_LIVE'
    elif fixture_catalog and callable(fixture_sender):
        catalog, mode = fixture_catalog, 'SUBSCRIPTION_FIXTURE'
    else:
        raise ValueError('INCOMPLETE_TEST_RESPONSE_PROVIDER')
    policy = {
        'execution_mode': mode, 'purpose': 'RESEARCH',
        'authorization_reference': 'local-workbench:' + name + ':' + stable_sha256(grant),
        'account_registration_sha256': catalog['registration_sha256'],
        'scope_sha256': digest(request['explicit_scope']),
        'maximum_calls': MAXIMUM_CALLS, 'maximum_elapsed_seconds': MAXIMUM_SECONDS,
        'maximum_response_utf8_bytes': envelope['maximum_response_utf8_bytes'],
        'credits_permission': 'USER_MANAGED_UNKNOWN', 'automatic_generation_retry': False,
    }
    bridge = ChatGPTSubscriptionProvider.create(root, run_path(root, name), request, envelope,
        config, policy, account_alias=ACCOUNT, model_catalog=catalog,
        context_profile=REVIEWED_CONTEXT_PROFILE, analysis_ingress=WIRE)
    titles = {}
    if progress is not None:
        from .progress import ObservedMaterialExecutor
        engine = bridge.pipeline.engine
        engine.executor = ObservedMaterialExecutor(engine.executor, progress)
    for _ in range(MAXIMUM_CALLS + 3):
        if cancelled():
            return bridge.cancel()['engine']['status']
        status = bridge.status()
        engine, ledger = status['engine'], status['subscription']
        if ledger['stop']:
            return ledger['stop']
        if engine['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED':
            review = match_review(root, design, engine)
            if review is None:
                return engine['status']
            profiles, company, declarations = review
            titles = {item['item_id']: item['question'] for item in engine['candidate_spec']['answer_items']}
            bridge.pipeline.review_templates(profiles, expected_state_sha256=engine['expected_state_sha256'])
            ready = bridge.pipeline.advance()
            if ready['status'] != 'EVIDENCE_REQUIREMENTS_REQUIRED':
                return ready['status']
            bridge.pipeline.register_requirements(company, declarations)
            if progress is not None:
                progress.freeze(declarations, titles, company)
                progress.resolve('plan', 'ready')
            bridge.pipeline.advance()
            continue
        if engine['status'] != 'AWAITING_RESPONSE':
            return engine['status']
        cost = reference_cost(ledger['known_usage'])
        if cost is None or cost >= REFERENCE_LIMIT_USD:
            reason = 'UNKNOWN_USAGE' if cost is None else 'API_REFERENCE_THRESHOLD_REACHED'
            bridge.ledger.stop(reason)
            return reason
        bridge.preflight()
        if cancelled():
            return bridge.cancel()['engine']['status']
        if progress is None:
            bridge.advance(fixture_sender=fixture_sender)
        else:
            observe, resolved = progress.model(engine['pending'], titles)
            updated = bridge.advance(fixture_sender=fixture_sender, observe_output=observe)
            resolved(updated['engine']['status'], updated['subscription'])
    raise RuntimeError('SUBSCRIPTION_WORKBENCH_BOUND_EXCEEDED')


def recover_saved_receipt(root, name):
    """Apply one original durable receipt under the adapter's execution lock."""
    bridge = ChatGPTSubscriptionProvider.open(run_path(root, name))
    with task_lock(bridge.ledger.directory / 'execution.lock'):
        snapshot = bridge.ledger.snapshot()
        if snapshot['stop']:
            return snapshot['stop']
        for row in snapshot['calls_by_state']:
            if row['state'] == 'SEND_INTENT':
                bridge.ledger.transition(row['id'], 'SEND_INTENT', 'UNKNOWN')
                bridge.ledger.stop('UNKNOWN')
                return 'UNKNOWN'
            if row['state'] in {'RECEIPT_COMPLETE', 'SUBMITTED'}:
                result = bridge._apply(row['id'])
                return result['subscription']['stop'] or 'RECEIPT_RESTORED'
    raise ValueError('NO_SAVED_SUBSCRIPTION_RECEIPT')
