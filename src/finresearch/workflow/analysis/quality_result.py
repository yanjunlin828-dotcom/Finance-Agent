"""Q8 read-only layered state; task_status is never evidence of a live process."""
import hashlib
import json
from contextlib import closing
import sqlite3
from pathlib import Path
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.execution import is_quality_revision
from finresearch.storage.local_paths import io_path


def project_result(tables, *, input_errors=(), process_ended=False, effective_writer_identity=None):
    """Snapshot rows -> states and recovery reasons, without schema migration.

    No model is contacted. UNKNOWN external effects retain reservations. A
    caller may assert process_ended only after its own coordinator has returned.
    Absent live-process evidence is explicitly unknown while work is in flight.
    """
    task = tables['task'][0]
    manifest = json.loads(task['manifest'])
    stages = tables.get('stage_status', [{}])[0]
    article = {r['name']: json.loads(r['payload']) for r in tables.get('article_artifact', [])}
    run = json.loads(tables['research_run'][0]['payload']) if tables.get('research_run') else {}
    research_result = run.get('result') or {}
    planning = json.loads(tables['planning_state'][0]['payload']) if tables.get('planning_state') else {}
    planning_invalid = planning.get('phase') == 'INVALID'
    planning_replan = planning.get('phase') == 'REPLAN_REQUIRED'
    work = tables.get('work_item', [])
    unknown = [r['id'] for r in work if r['state'] == 'UNKNOWN']
    in_flight = [r['id'] for r in work if r['state'] in {'STARTED', 'RUNNING', 'UNKNOWN', 'RESERVED'} and not r.get('receipt')]
    unresolved_actions = [r['key'] for r in tables.get('action', []) if r['status'] in {'RUNNING', 'UNKNOWN'} and not r.get('payload')]
    unknown.extend(r['key'] for r in tables.get('action', []) if r['status'] == 'UNKNOWN')
    validation = article.get('validation')
    failure = article.get('failure')
    resource_stop = article.get('resource_stop')
    cancelled = bool(task.get('cancel')) or task['status'] == 'CANCELLED'
    published = 'publication' in article and stages.get('publication') == 'PUBLISHED'
    research_status = research_result.get('status')
    research_state = ('CANCELLED' if cancelled else 'READY' if research_status == 'READY_FOR_WRITER'
        else 'LIMITED' if research_status == 'LIMITED_READY_FOR_WRITER'
        else 'FAILED' if planning_invalid or 'INVALID' in str(research_status) or task['status'] == 'FAILED'
        else 'BLOCKED')
    article_state = ('BLOCKED' if cancelled else 'UNKNOWN' if unknown else
        'VALIDATED' if validation and validation.get('accepted') else
        'FAILED' if validation and not validation.get('accepted') else
        'BLOCKED' if failure or resource_stop else 'WRITING' if article.get('freeze') and in_flight else
        'VALIDATED' if stages.get('article') == 'VALIDATED' else 'NOT_STARTED')
    reasons = list(input_errors)
    if research_status == 'RESOURCE_STOPPED' or resource_stop:
        reasons.append('BATCH_RESOURCE_STOP_NO_AUTOMATIC_RETRY')
    if planning_invalid:
        reasons.append('PLANNING_OUTPUT_INVALID_NO_AUTOMATIC_REPAIR')
    if planning_replan:
        reasons.append('REPLAN_REQUIRES_NEW_TASK_NO_AUTOMATIC_RESEND')
    if 'INVALID' in str(research_status):
        reasons.append('RESEARCH_OUTPUT_INVALID_NO_AUTOMATIC_REPAIR')
    freeze = article.get('freeze')
    revision = tables.get('research_head', [{}])[0].get('revision')
    if freeze and freeze.get('input_revision') != revision:
        reasons.append('FROZEN_REVISION_CHANGED')
    if not is_quality_revision(manifest.get('execution_contract_revision')):
        reasons.append('HISTORICAL_CONTRACT_READ_ONLY')
    if manifest.get('execution_contract_revision') == 'unified_quality_2':
        reasons.append('C1_CANDIDATE_STAGES_CLOSED_UNTIL_ADAPTER_ACCEPTANCE')
    if cancelled:
        reasons.append('CANCELLED_NO_LATE_ACCEPTANCE')
    if unknown:
        reasons.append('EXTERNAL_EFFECT_UNKNOWN_NO_RESEND')
    if in_flight or unresolved_actions:
        reasons.append('IN_FLIGHT_OR_UNRESOLVED_ACTION_NO_RESEND')
    if validation and not validation.get('accepted'):
        reasons.append('REJECTED_DRAFT_NO_AUTOMATIC_REPAIR')
    if task['status'] in {'BLOCKED', 'FAILED'}:
        reasons.append('TERMINAL_LIFECYCLE')
    writer_identity = effective_writer_identity or freeze
    writer = next((r for r in work if writer_identity and r['id'] == writer_identity['work_item_id']), None)
    if failure and not (writer and writer.get('receipt')):
        reasons.append('ARTICLE_BLOCKED_WITHOUT_RELIABLE_RECEIPT')
    recovery = ('READ_PUBLICATION' if published and not input_errors else 'BLOCKED' if reasons else
        'CONTINUE_FROM_RELIABLE_WRITER_RECEIPT' if writer and writer.get('receipt') else
        'CONTINUE_FROM_CHECKPOINT')
    process_state = ('STOPPED' if process_ended else 'UNKNOWN' if in_flight or unresolved_actions else
        'STOPPED' if planning_invalid or planning_replan or run.get('phase') == 'STOPPED' or task['status'] in {'COMPLETED','PARTIAL','CANCELLED','FAILED','BLOCKED'} else 'UNKNOWN')
    return {'schema_version': 1, 'contract_revision': manifest.get('execution_contract_revision'),
        'process_state': process_state, 'process_evidence': 'CALLER_RETURNED' if process_ended else 'LEDGER_SNAPSHOT_NO_LIVENESS_PROBE',
        'research_state': research_state, 'article_state': article_state,
        'publication_state': 'PUBLISHED' if published else 'NOT_PUBLISHED',
        'semantic_review': 'NOT_INDEPENDENTLY_VERIFIED', 'maximum_writer_repairs': int(effective_writer_identity is not None),
        'original_task_status': task['status'], 'research_phase': run.get('phase'),
        'research_stop_reason': research_result.get('stop_reason'),
        'planning_state': planning.get('phase'), 'planning_failure_reason': planning.get('reason') if planning_invalid else None,
        'in_flight_work_ids': in_flight, 'unknown_effect_ids': sorted(set(unknown)),
        'recovery': {'action': recovery, 'reasons': list(dict.fromkeys(reasons)),
            'automatic_resend': False, 'writer_repairs_enabled': False, 'execution_requires_input_revalidation': True},
        'formal_article_available': published and not input_errors, 'research_readable': bool(tables.get('analysis_commit')),
        'rejected_draft_readable': 'draft' in article and not published}


def read_result_summary(directory: Path, *, source_root=None, process_ended=False):
    """Read original SQLite and input hashes; never instantiate a mutable store."""
    directory = io_path(directory).resolve(strict=True)
    from finresearch.storage.sqlite_uri import readonly_uri
    with closing(sqlite3.connect(readonly_uri(directory/'session.sqlite'), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tables = {name: [dict(r) for r in conn.execute('SELECT * FROM ' + name)] for name in
            ('task', 'stage_status', 'planning_state', 'research_run', 'article_artifact', 'research_head', 'work_item', 'action', 'analysis_commit', 'experiment_batch', 'experiment_call') if name in names}
        effective_writer, writer_binding_error = None, None
        if 'writer_repair_binding' in names:
            from finresearch.storage.session_store import UnsafeResume
            from finresearch.workflow.writing.context_writer_repair_ingress import effective_freeze
            try:
                freeze = next((json.loads(r['payload']) for r in tables.get('article_artifact', []) if r['name']=='freeze'), None)
                if freeze is None: raise UnsafeResume('Writer repair has no original freeze')
                identity = effective_freeze(conn, freeze)
                if identity != freeze: effective_writer = identity
            except (ValueError, KeyError, sqlite3.Error, UnsafeResume):
                writer_binding_error = 'WRITER_REPAIR_BINDING_INVALID'
    errors = []
    if writer_binding_error: errors.append(writer_binding_error)
    for name, rows in tables.items():
        for row in rows:
            payload = row.get('payload') or row.get('manifest') or row.get('receipt')
            if payload and row.get('digest') and stable_sha256(json.loads(payload)) != row['digest']:
                errors.append('LEDGER_HASH_INVALID:' + name)
    if source_root is not None:
        source_root = io_path(source_root)
        manifest = json.loads(tables['task'][0]['manifest'])
        for relative, digest in manifest['input_lock'].items():
            path = (source_root/relative).resolve()
            if not path.is_relative_to(source_root) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                errors.append('SOURCE_LOCK_INVALID:' + relative)
    # Publication state records a historical DB commit, whereas readability
    # requires the original sealed bytes to still be present and hash correct.
    publication_checked = False
    for row in tables.get('article_artifact', []):
        if row['name'] != 'publication':
            continue
        from finresearch.workflow.writing.article_publication import FILES
        from finresearch.storage.research_store_v2 import encoded
        saved = json.loads(row['payload'])['manifest']
        publication_checked = True
        sealed = directory/'publications'/stable_sha256(saved)
        try:
            if (sealed/'manifest.json').read_bytes() != encoded(saved).encode('utf-8'):
                errors.append('PUBLICATION_FILE_INVALID:manifest.json')
        except OSError:
            errors.append('PUBLICATION_FILE_INVALID:manifest.json')
        for field, name in FILES.items():
            try:
                if hashlib.sha256((sealed/name).read_bytes()).hexdigest() != saved.get(field):
                    errors.append('PUBLICATION_FILE_INVALID:' + name)
            except OSError:
                errors.append('PUBLICATION_FILE_INVALID:' + name)
    result = project_result(tables, input_errors=errors, process_ended=process_ended,
        effective_writer_identity=effective_writer)
    if tables.get('experiment_batch'):
        from finresearch.workflow.experiments.experiment_diagnostics import project_batch_calls
        try:
            result['experiment'] = project_batch_calls(tables)
        except (ValueError, OSError, sqlite3.Error) as exc:
            errors.append('BATCH_ACCOUNTING_INVALID:' + type(exc).__name__)
            result['recovery']['action'] = 'BLOCKED'
            result['recovery']['reasons'].append(errors[-1])
    result['input_integrity'] = 'INVALID' if errors else 'CHECKED' if source_root is not None else 'NOT_CHECKED'
    result['publication_integrity'] = ('INVALID' if any(e.startswith('PUBLICATION_FILE_INVALID:') for e in errors)
        else 'CHECKED' if publication_checked else 'NOT_PUBLISHED')
    return result
