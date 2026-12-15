"""Read-only C1 accounting diagnostics; absent usage is never measured zero."""
from datetime import datetime
import json
from pathlib import Path
from contextlib import closing
import sqlite3

from finresearch.contracts.context_quality_v2 import BatchPolicy
from finresearch.contracts.experiment import BatchAuthorization
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.experiment_budget import ExperimentBudget
from finresearch.storage.sqlite_uri import readonly_uri
from finresearch.storage.local_paths import io_path


def read_batch(path):
    path = io_path(path).resolve(strict=True)
    with closing(sqlite3.connect(readonly_uri(path), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        row = conn.execute('SELECT policy,digest FROM batch WHERE id=1').fetchone()
        raw = json.loads(row['policy'])
        if stable_sha256(raw) != row['digest']:
            raise ValueError('批次策略摘要不一致')
        policy = (BatchAuthorization if raw.get('schema_version') == 2 else BatchPolicy).model_validate(raw)
        if isinstance(policy, BatchAuthorization):
            if path != ExperimentBudget.canonical_path(policy) or json.loads(path.with_suffix('.policy.json').read_text(encoding='utf-8')) != raw:
                raise ValueError('批次路径或冻结标记不一致')
        # Reuse the accounting calculation without constructing a mutable DB.
        reader = object.__new__(ExperimentBudget)
        reader.policy = policy
        result = reader._snapshot(conn)
        result.update(batch_id=policy.batch_id, policy_sha256=row['digest'])
        return result


def project_batch_calls(tables):
    bindings = tables.get('experiment_batch', [])
    if not bindings:
        return None
    row = bindings[0]
    binding = json.loads(row['payload'])
    if stable_sha256(binding) != row['digest']:
        raise ValueError('任务批次绑定摘要不一致')
    snapshot = read_batch(binding['ledger_path'])
    if snapshot['policy_sha256'] != binding['policy_sha256'] or snapshot['batch_id'] != binding['batch_id']:
        raise ValueError('批次身份与任务绑定不一致')
    receipts = {r['id']: json.loads(r['receipt']) for r in tables.get('work_item', []) if r.get('receipt')}
    calls = []
    for r in tables.get('experiment_call', []):
        frozen = json.loads(r['payload'])
        if stable_sha256(frozen) != r['digest']:
            raise ValueError('调用绑定摘要不一致')
        reservation = next((x for x in snapshot['reservations'] if x['call_id'] == frozen['call_id']), None)
        if reservation is None or reservation['identity'] != stable_sha256(frozen['identity']):
            raise ValueError('调用预留与实际身份不一致')
        receipt = receipts.get(r['work_id'])
        audit = receipt.get('transport_audit', {}) if receipt else {}
        duration = None
        if audit.get('started_at_utc') and audit.get('finished_at_utc'):
            duration = (datetime.fromisoformat(audit['finished_at_utc']) - datetime.fromisoformat(audit['started_at_utc'])).total_seconds()
        usage = audit.get('usage')
        prompt_tokens = usage.get('prompt_tokens') if isinstance(usage, dict) else None
        bound_gap = (frozen['identity']['wire_utf8_bytes'] - prompt_tokens
            if type(prompt_tokens) is int and prompt_tokens >= 0 else None)
        calls.append({'work_item_id': r['work_id'], 'call_id': frozen['call_id'],
            'role': frozen['identity']['packet_identity']['role'], 'state': reservation['state'],
            'wire_utf8_bytes': frozen['identity']['wire_utf8_bytes'],
            'input_token_upper_bound_from_wire_bytes': frozen['identity']['wire_utf8_bytes'],
            'maximum_output_tokens': frozen['identity']['maximum_output_tokens'],
            'input_tokens_estimate': None, 'token_estimation_error': None,
            'wire_byte_upper_bound_minus_provider_prompt_tokens': bound_gap,
            'calibration_semantics': 'UPPER_BOUND_GAP_NOT_TOKENIZER_ESTIMATION_ERROR',
            'reservation_upper_bound': reservation['estimate'], 'settled_cost_estimate': reservation['cost'],
            'provider_usage': audit.get('usage'), 'usage_semantics': 'PROVIDER_REPORTED_REASONING_IS_NOT_ADDED_TO_COMPLETION',
            'finish_reason': audit.get('finish_reason'), 'elapsed_seconds': duration,
            'result': next((x for x in snapshot['results'] if x['call_id'] == frozen['call_id']), None),
            'receipt_available': receipt is not None})
    return {'batch': snapshot, 'calls': calls, 'automatic_resend': False,
        'cost_semantics': 'ESTIMATES_NOT_PROVIDER_INVOICE', 'semantic_certification': False}


def read_diagnostics(directory):
    directory = io_path(directory).resolve(strict=True)
    with closing(sqlite3.connect(readonly_uri(directory / 'session.sqlite'), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tables = {name: [dict(r) for r in conn.execute('SELECT * FROM ' + name)] for name in
            ('experiment_batch', 'experiment_call', 'work_item') if name in names}
    return project_batch_calls(tables)
