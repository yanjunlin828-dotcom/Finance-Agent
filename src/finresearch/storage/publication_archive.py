"""Verify original sealed pipeline publications without opening an executor.

This reads stored JSON contracts, never normalizes them with today's codec or
replays financial/semantic validation. Execution source locks remain separate.
"""
import hashlib
import json
import re
import sqlite3
from contextlib import closing

from finresearch.contracts.metrics import stable_sha256
from .local_paths import io_path
from .sqlite_uri import readonly_uri
from .research_store_v2 import encoded
from .session_store import UnsafeResume


_FILES = {'article_sha256': 'article.json', 'citation_map_sha256': 'citation_map.json',
          'report_sha256': 'report.md', 'final_state_sha256': 'final_state.json',
          'context_sha256': 'context.json', 'validation_sha256': 'validation.json'}
_WORKFLOWS = {'CONTEXT_PIPELINE_OFFLINE_1', 'CONTEXT_PIPELINE_OFFLINE_2'}


def _require(condition, message):
    if not condition:
        raise UnsafeResume('Archive: ' + message)


def _path(base, *parts):
    path = io_path(base.joinpath(*parts))
    _require(path.is_relative_to(base) and path != base, 'path outside original archive')
    return path


def _hash_name(value):
    _require(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value), 'invalid content address')
    return value + '.json'


def _json(path):
    return json.loads(path.read_bytes())


def _row(conn, query, args=(), *, label):
    row = conn.execute(query, args).fetchone()
    _require(row is not None, label + ' missing')
    value = json.loads(row[0])
    _require(stable_sha256(value) == row[1], label + ' digest differs')
    return value


def _artifact(conn, name):
    return _row(conn, 'SELECT payload,digest FROM article_artifact WHERE name=?', (name,), label=name)


def _statement_receipts(conn, targets):
    """Verify archived structured references against original acquisition and confirmation bytes."""
    statements = [t['statement'] for t in targets if t.get('kind') == 'STRUCTURED_FIELD']
    if not statements:
        return
    raw_digests, confirmed = set(), set()
    for name, body, digest in conn.execute("SELECT name,payload,digest FROM action WHERE status='DONE' "
            "AND name IN ('PUBLIC_INCOME_STATEMENT','PUBLIC_INCOME_STATEMENT_CONFIRMATION')"):
        value = json.loads(body)
        _require(stable_sha256(value) == digest, 'original statement receipt digest differs')
        if name == 'PUBLIC_INCOME_STATEMENT':
            actual = hashlib.sha256(value['response'].encode('utf-8')).hexdigest()
            _require(actual == value['sha256'], 'original statement response bytes differ')
            raw_digests.add(actual)
        elif value['accepted']:
            confirmed.add(stable_sha256(value['proof']))
    for statement in statements:
        _require(statement['response_sha256'] in raw_digests and stable_sha256(statement) in confirmed,
                 'structured citation has no matching original response and confirmation')


def _reviewed_authority(conn, config, task, stage, spec_sha):
    """Compare original identities/digests, not current compiler output."""
    profile = config['profile_manifest']
    identity = _row(conn, 'SELECT payload,digest FROM context_requirement_authority WHERE id=1', label='C2 identity')
    run = _row(conn, 'SELECT payload,digest FROM context_run_requirements WHERE id=1', label='C2 run')
    planning = _row(conn, 'SELECT payload,digest FROM context_parent_templates WHERE id=1', label='planning templates')
    companies = {}
    for company, payload, digest in conn.execute('SELECT company,payload,digest FROM context_company_requirements'):
        value = json.loads(payload)
        _require(value['company_id'] == company and stable_sha256(value) == digest, 'C2 company digest differs')
        companies[company] = digest
    source_sha = stable_sha256(task['input_lock'])
    _require(profile['profile'] == config['workflow']
             and identity['authority_revision'] == profile['versions']['authority']
             and identity['profile_manifest_sha256'] == stable_sha256(profile)
             and identity['context_profile'] == config['workflow']
             and identity['task_id'] == task['task_id']
             and identity['execution_contract_revision'] == task['execution_contract_revision']
             and identity['source_lock_sha256'] == source_sha
             and identity['protocol_sha256'] == task['input_lock'][profile['protocol']['path']]
             and identity['runtime_sha256'] == task['runtime_sha256'], 'C2 original identity differs')
    _require(run['contract_revision'] == profile['versions']['run_requirements']
             and run['authority_identity_sha256'] == stable_sha256(identity)
             and run['planning_templates_sha256'] == stable_sha256(planning)
             and run['company_freezes'] == companies and bool(companies)
             and run['task_id'] == task['task_id'] and run['spec_sha256'] == spec_sha
             and run['goal_version'] == task['spec']['goal_version']
             and run['context_profile'] == config['workflow'] and run['source_lock_sha256'] == source_sha
             and planning['task_id'] == task['task_id'] and planning['spec_sha256'] == spec_sha
             and planning['source_lock_sha256'] == source_sha
             and stage['profile_manifest_sha256'] == stable_sha256(profile)
             and stage['requirements_sha256'] == stable_sha256(run), 'C2 original run binding differs')


def _publication(conn, directory, config):
    _require(conn.execute('PRAGMA user_version').fetchone()[0] == 2, 'unsupported database format')
    task = _row(conn, 'SELECT manifest,digest FROM task WHERE id=1', label='task')
    root = io_path(config['source_root'])
    config_paths = {name: (directory / name).relative_to(root).as_posix()
                    for name in ('pipeline.json', 'pipeline_identity.json')}
    if 'analysis_ingress' in config or 'planning_ingress' in config or any(key in task['input_lock'] for key in config_paths.values()):
        # Verify the original opaque bytes, not today's ingress implementation.
        # This reader must work after source upgrades without enabling resume.
        for name, key in config_paths.items():
            _require(task['input_lock'].get(key) == hashlib.sha256(_path(directory, name).read_bytes()).hexdigest(),
                     'original task interface config lock differs')
    status, cancel = conn.execute('SELECT status,cancel FROM task WHERE id=1').fetchone()
    revision, spec_sha, frozen = conn.execute('SELECT revision,spec_sha256,frozen FROM research_head WHERE id=1').fetchone()
    stages = conn.execute('SELECT article,publication FROM stage_status WHERE id=1').fetchone()
    _require(task['schema_version'] == 2 and task['execution_contract_revision'] == 'unified_quality_1',
             'unsupported original execution format')
    _require(status in {'COMPLETED', 'PARTIAL'} and cancel == 0 and frozen == 1
             and stages == ('VALIDATED', 'PUBLISHED'), 'task has no sealed publication')
    manifest = _artifact(conn, 'publication')['manifest']
    _require(manifest['schema_version'] == 3 and manifest['contract_revision'] == 'unified_quality_1'
             and manifest['semantic_review'] == 'NOT_INDEPENDENTLY_VERIFIED', 'unsupported publication format')
    _require(manifest['task_id'] == task['task_id'] and manifest['final_revision'] == revision
             and manifest['spec_sha256'] == spec_sha == stable_sha256(task['spec']), 'task/publication identity differs')
    research = _path(directory, 'research')
    published = _path(research, 'publications', _hash_name(stable_sha256(manifest))[:-5])
    _require(_path(published, 'manifest.json').read_bytes() == encoded(manifest).encode('utf-8'), 'manifest bytes differ')
    outputs = {}
    for field, name in _FILES.items():
        content = _path(published, name).read_bytes()
        _require(hashlib.sha256(content).hexdigest() == manifest[field], name + ' hash differs')
        outputs[name] = content.decode('utf-8') if name.endswith('.md') else json.loads(content)
    _statement_receipts(conn, outputs['citation_map.json']['targets'])
    work_id = manifest['work_item_id']
    saved_packet = _row(conn, 'SELECT payload,digest FROM packet_manifest WHERE work_id=?', (work_id,), label='writer packet')
    identity = saved_packet['identity']
    packet_name = _hash_name(identity['packet_sha256'])
    _require(saved_packet['relative_path'] == 'packets/' + packet_name, 'writer packet path differs')
    raw_packet = _path(research, 'packets', packet_name).read_bytes()
    _require(hashlib.sha256(raw_packet).hexdigest() == identity['packet_sha256'], 'writer packet bytes differ')
    packet = json.loads(raw_packet)
    receipt = _row(conn, 'SELECT receipt,digest FROM work_item WHERE id=?', (work_id,), label='writer receipt')
    context, final = outputs['context.json'], outputs['final_state.json']
    _require(identity['role'] == 'WRITER' and identity['work_item_id'] == work_id
             and identity['packet_sha256'] == manifest['final_packet_sha256']
             and identity['spec_sha256'] == spec_sha and identity['input_revision'] == revision
             and identity['goal_version'] == task['spec']['goal_version']
             and packet['work_item_id'] == work_id and packet['input_revision'] == revision
             and packet['final_revision'] == revision and packet['spec'] == task['spec']
             and context['writer_packet'] == packet and context['identity'] == identity
             and stable_sha256(context['actual_messages']) == identity['prompt_sha256']
             and stable_sha256(receipt) == manifest['receipt_sha256']
             and _artifact(conn, 'freeze') == identity, 'writer/receipt/context identity differs')
    _require(_artifact(conn, 'draft') == outputs['article.json']
             and _artifact(conn, 'validation') == outputs['validation.json']
             and outputs['validation.json']['accepted'] is True
             and final['overall_status'] == status and final['final_revision'] == revision
             and final['publication_status'] == 'PUBLISHED'
             and final['workflow'] == config['workflow'], 'original publication state differs')
    binding = context['context_author_binding']
    stage = binding['stage']
    _require(binding['execution_scope'] == stage['execution_scope'] == 'CONTEXT_PIPELINE_OFFLINE'
             and stage['workflow'] == config['workflow'] and stage['parent_task_id'] == task['task_id']
             and stage['input_revision'] == revision
             and packet['context_policy']['stage_id'] == stable_sha256(stage), 'original C5 stage differs')
    handoff = _json(_path(research, 'author_handoffs', _hash_name(stage['c5_artifact_id'])))
    _require(stable_sha256(handoff) == stage['c5_artifact_id'] == binding['c5_artifact_sha256']
             and handoff['projection']['identity'] == binding['c5_projection_identity']
             and handoff['projection']['manifest'] == binding['c5_delivered_manifest']
             and handoff['handoff']['obligations'] == binding['author_obligations'], 'original C5 artifact differs')
    if config['workflow'] == 'CONTEXT_PIPELINE_OFFLINE_2':
        _reviewed_authority(conn, config, task, stage, spec_sha)
    return {'mode': 'VERIFIED_ARCHIVE_READ_ONLY', 'execution_allowed': False,
            'verification_scope': 'ORIGINAL_PUBLICATION_INTEGRITY_NOT_CURRENT_FINANCIAL_OR_SEMANTIC_REVALIDATION',
            'original_workflow': config['workflow'], 'original_source_lock_sha256': stable_sha256(task['input_lock']),
            'publication': {'status': 'PUBLISHED', 'manifest': manifest, 'directory': str(published), 'outputs': outputs}}


def read_archive(source_root, directory):
    """Read a sealed original archive. No task initialization or file recovery."""
    try:
        root, directory = io_path(source_root), io_path(directory)
        _require(directory.is_relative_to(_path(root, 'storage', 'pipeline_runs')),
                 'run outside pipeline_runs')
        config = _json(_path(directory, 'pipeline.json'))
        _require(config['workflow'] in _WORKFLOWS, 'unsupported workflow')
        _require(_json(_path(directory, 'pipeline_identity.json')) == {'sha256': stable_sha256(config)}
                 and io_path(config['directory']) == directory and io_path(config['source_root']) == root,
                 'original interface identity/path differs')
        database = _path(directory, 'research', 'session.sqlite')
        _require(database.is_file(), 'original database missing')
        with closing(sqlite3.connect(readonly_uri(database), uri=True)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            return _publication(conn, directory, config)
    except (OSError, sqlite3.DatabaseError, ValueError, KeyError, TypeError, IndexError) as exc:
        if isinstance(exc, UnsafeResume):
            raise
        raise UnsafeResume('Archive: original sealed records cannot be verified') from exc
