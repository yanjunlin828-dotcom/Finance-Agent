"""Read-only scenario estimates from actual complete messages, not byte=tokens."""
from decimal import Decimal
import json
import re

from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.contracts.live_v2 import LiveModelConfig
from finresearch.model.live_v2 import request_body

MILLION = Decimal(1000000)
RATES = {'off_peak': {'miss': '0.15', 'hit': '0.003', 'output': '0.60'},
         'peak': {'miss': '0.30', 'hit': '0.006', 'output': '1.20'}}


def amount(incoming, outgoing, *, period, cache_hit_tokens=0):
    if any(type(v) is not int or v < 0 for v in (incoming, outgoing, cache_hit_tokens)) or cache_hit_tokens > incoming:
        raise ValueError('Token counts must be nonnegative integers, with cache hits within input')
    r = RATES[period]
    return (Decimal(incoming-cache_hit_tokens)*Decimal(r['miss']) +
            Decimal(cache_hit_tokens)*Decimal(r['hit']) + Decimal(outgoing)*Decimal(r['output'])) / MILLION


def message_estimate(messages):
    text = ''.join(m['content'] for m in messages)
    # Broad scenarios only. JSON IDs/schema punctuation can tokenize very
    # differently from English; exact token IDs require the supplier tokenizer.
    cjk = len(re.findall(r'[\u3400-\u9fff]', text))
    other = len(text)-cjk
    low = cjk + (other + 3)//4 + 8*len(messages)
    high = 2*cjk + (other + 1)//2 + 16*len(messages)
    return {'content_characters': len(text), 'cjk_characters': cjk,
            'content_utf8_bytes': len(text.encode('utf-8')),
            'input_token_scenarios': {'low': low, 'high': high},
            'method': 'HEURISTIC_CJK_1_TO_2_OTHER_0_25_TO_0_5_TOKENS_PER_CHARACTER_NOT_TOKENIZER',
            'not_a_guaranteed_interval': True}


def estimate_run(root, directory):
    root, directory = io_path(root), io_path(directory)
    profile = json.loads((root/'configs/providers/deepseek_flash_1017.json').read_text(encoding='utf-8'))
    config = LiveModelConfig.model_validate(profile)
    rows = []
    for path in sorted((directory/'requests').glob('*.json')):
        request = json.loads(path.read_text(encoding='utf-8'))
        role = request['identity']['role']
        rows.append({'request_id': request['request_id'], 'role': role,
                     'provider_wire_utf8_bytes': len(encoded(request_body(config,role,request['messages'])).encode('utf-8')),
                     **message_estimate(request['messages'])})
    if not rows:
        raise ValueError('No actual exported messages to estimate')
    totals = {k: sum(r['input_token_scenarios'][k] for r in rows) for k in ('low','high')}
    # Explicit workload assumptions, independent of synthetic response lengths.
    output_per_call = {'PLANNER': (2000,6000), 'ANALYSIS': (4000,12000), 'WRITER': (4000,10000)}
    outgoing = {k: sum(output_per_call[r['role']][i] for r in rows) for i,k in enumerate(('low','high'))}
    scenarios = {period: {k: str(amount(totals[k], outgoing[k], period=period)) for k in ('low','high')}
                 for period in RATES}
    caps = sum(profile['maximum_output_tokens'][r['role']] for r in rows)
    return {'model': 'deepseek-flash', 'expected_checkpoint': 'DeepSeek-V4.1-Flash-1017',
        'pricing_checked_at': '2026-10-24', 'pricing_source': profile['pricing_source'], 'rates_usd_per_million': RATES,
        'calls': len(rows), 'requests': rows, 'input_token_scenarios': totals, 'output_token_scenarios': outgoing,
        'output_assumptions_per_call': output_per_call, 'no_cache_cost_usd_scenarios': scenarios,
        'fixed_exported_requests_reservation_upper_bound_usd': str(amount(
            sum(r['provider_wire_utf8_bytes'] for r in rows), caps, period='peak')),
        'upper_bound_semantics': 'ACTUAL_WIRE_BYTES_AS_TOKEN_UPPER_BOUND_PLUS_CONFIGURED_OUTPUT_CAPS_FOR_EXPORTED_REQUESTS_ONLY_NOT_TASK_BUDGET',
        'limits': ['NOT_A_PROVIDER_TOKEN_COUNT_OR_REAL_INVOICE', 'NOT_A_CERTIFIED_NORMAL_COST_RANGE',
                   'NO_FUTURE_RECHECK_OR_INVALID_RESPONSE_RETRY_INCLUDED', 'NO_ASSUMED_CACHE_DISCOUNT'],
        'generation_calls_performed': 0}
