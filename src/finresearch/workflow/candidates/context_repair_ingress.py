"""Explicit offline delta registration over an immutable complete semantic C3.

The transport packet differs from its semantic base only in work_item_id. The
actual prompt/schema and raw delta belong to the new registered work, while
original financial checking consumes the exact complete base. Binding is in the
same packet-registration transaction; there is no second acceptance or budget.
"""
import copy
import hashlib
import json
from pathlib import Path
from contextlib import closing
import sqlite3
from types import SimpleNamespace

from finresearch.contracts.context_candidates import parse_candidate_record
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisResponseQuality
from finresearch.contracts.research_v2 import PacketIdentity
from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.storage.sqlite_uri import readonly_uri
from finresearch.workflow.orchestration.session_executor import atomic_artifact, validate_input_lock
from finresearch.workflow.candidates.context_repair_compiler import build_delta_request, compose_delta

WIRE = 'CONTEXT_ANALYSIS_DELTA_1'
VERSION = 'context-repair-ingress-1'
ROOT = io_path(__file__).parents[4]


def _read(path):
    return json.loads(io_path(path).read_text('utf8'))


def _row(conn, *, base_work=None, repair_work=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analysis_repair_binding'").fetchone():
        return None
    key, value = ('base_work', base_work) if base_work is not None else ('repair_work', repair_work)
    row = conn.execute('SELECT base_work,repair_work,payload,digest FROM analysis_repair_binding WHERE ' + key + '=?', (value,)).fetchone()
    if row is None:
        return None
    value = json.loads(row[2])
    if (stable_sha256(value) != row[3] or value['base_identity']['work_item_id'] != row[0]
            or value['repair_identity']['work_item_id'] != row[1]):
        raise UnsafeResume('Original repair registration authority changed')
    for field, work in [('base_identity', row[0]), ('repair_identity', row[1])]:
        registered = conn.execute('SELECT payload,digest FROM packet_manifest WHERE work_id=?', (work,)).fetchone()
        packet = json.loads(registered[0]) if registered else None
        if packet is None or stable_sha256(packet) != registered[1] or packet['identity'] != value[field]:
            raise UnsafeResume('Repair mapping differs from original registered packet identities')
        if field == 'repair_identity' and packet.get('context_binding') != {'wire': WIRE, 'artifact_id': value['artifact_id']}:
            raise UnsafeResume('Repair mapping differs from original registered interpretation')
    return value


def replacement_work(session, work):
    """Map only an explicitly superseded uncalled base; old tasks stay unchanged."""
    with session.store.transaction() as conn:
        row = _row(conn, base_work=work)
    return row['repair_identity']['work_item_id'] if row is not None else work


def semantic_context(context):
    """Caller must have loaded/verified the actual registered context first."""
    return context['repair']['base_context'] if 'repair' in context else context


def _source_seal(source, candidate, context, receipt):
    directory = source.session.directory
    files = [directory / 'session.sqlite',
        directory / 'analysis_candidates' / (candidate.candidate_id + '.json'),
        directory / 'projection_candidates' / (candidate.binding.context_artifact_id + '.json'),
        directory / 'analysis_messages' / (candidate.binding.identity.prompt_sha256 + '.json')]
    with task_lock(source.session.lock_path):
        source.assembler.sources.validate_stored_session(source.session)
        if (_read(files[1]) != candidate.model_dump(mode='json')
                or _read(files[2]) != {k: v for k, v in context.items() if k != 'artifact_id'}
                or _read(files[3]) != context['projection']['messages']
                or source.session.store.work(candidate.binding.identity.work_item_id)['receipt'] != receipt):
            raise UnsafeResume('Repair source changed before its original-byte seal')
        return {'run': directory.parent.relative_to(ROOT).as_posix(),
            'files': {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            'input_lock': source.session.store.task()['manifest']['input_lock']}


def _artifact(base, request, frozen, proof, candidate, source_context, receipt, seal):
    packet = copy.deepcopy(base['canonical_packet'])
    packet['work_item_id'] = 'repair-analysis-' + frozen['scope']['scope_id'].removeprefix('repair-scope-')
    payload = json.loads(request['messages'][1]['content'])
    identity = {**base['projection']['identity'], 'canonical_packet_sha256': stable_sha256(packet),
        'projection_sha256': stable_sha256(payload), 'schema_sha256': request['schema_sha256'],
        'messages_sha256': request['prompt_sha256'],
        'selection_rules_sha256': stable_sha256({'version': VERSION, 'scope_id': frozen['scope']['scope_id']})}
    projection = {'status': 'READY', 'identity': identity, 'messages': request['messages'],
        'schema': request['schema'], 'requested_schema': request['schema'], 'payload': payload,
        'measurement': request['measurement'], 'maximum_bytes': base['projection']['maximum_bytes'],
        'maximum_message_bytes': base['projection']['maximum_message_bytes'],
        'system_prompt': request['messages'][0]['content'], 'message_format': 'CONTEXT_REPAIR_REQUEST_1'}
    return {'work_item_id': packet['work_item_id'], 'canonical_packet': packet,
        'registry': base['registry'], 'requirements_binding': base['requirements_binding'],
        'analysis_ingress': base['analysis_ingress'], 'context_policy': base['context_policy'],
        'source_acceptance_sha256': base['source_acceptance_sha256'], 'execution_enabled': False,
        'projection': projection, 'repair': {'version': VERSION, 'offline_only': True,
            'request': request, 'freeze': frozen, 'reuse_proof': proof,
            'candidate': candidate.model_dump(mode='json'), 'base_context': base,
            'source_context': source_context, 'source_receipt': receipt, 'source_seal': seal}}


def _packet_identity(artifact, base_identity):
    return PacketIdentity.model_validate({**base_identity,
        'work_item_id': artifact['work_item_id'], 'packet_sha256': stable_sha256(artifact['canonical_packet']),
        'prompt_sha256': artifact['projection']['identity']['messages_sha256'],
        'schema_sha256': artifact['projection']['identity']['schema_sha256'],
        'interpretation_sha256': interpretation(stable_sha256(artifact))})


def interpretation(artifact_id):
    return stable_sha256({'artifact_id': artifact_id, 'repair_ingress': VERSION, 'wire': WIRE,
                          'acceptance': 'ORIGINAL_COMPLETE_C4_AND_CAS_WITH_EXPLICIT_COMPOSITION'})


def _verify_artifact(directory, identity, artifact, conn):
    """No new call permission, no OS lock, no nested write transaction."""
    from finresearch.workflow.analysis.context_analysis import load_context
    from finresearch.workflow.candidates.context_candidates import CandidateCapture
    from finresearch.workflow.choices.context_choices import build_choice_catalog
    repair = artifact['repair']
    if repair['version'] != VERSION or repair['offline_only'] is not True:
        raise UnsafeResume('Unknown repair registration contract')
    base_identity = PacketIdentity.model_validate(repair['freeze']['scope']['target_base_identity'])
    row = conn.execute('SELECT payload,digest FROM packet_manifest WHERE work_id=?', (base_identity.work_item_id,)).fetchone()
    base_registration = json.loads(row[0]) if row else None
    if (base_registration is None or stable_sha256(base_registration) != row[1]
            or base_registration['identity'] != base_identity.model_dump(mode='json')):
        raise UnsafeResume('Repair has no original complete base registration')
    from finresearch.contracts.quality_v1 import AnalysisPacketQuality
    base_packet = AnalysisPacketQuality.model_validate(repair['base_context']['canonical_packet'])
    base = load_context(directory, base_identity, base_packet)
    if base != repair['base_context'] or 'repair' in base:
        raise UnsafeResume('Repair cannot replace or recursively wrap another semantic base')
    raw_base = (directory / base_registration['relative_path']).read_bytes()
    if (hashlib.sha256(raw_base).hexdigest() != base_identity.packet_sha256
            or json.loads(raw_base) != base['canonical_packet']):
        raise UnsafeResume('Original complete base packet changed')
    source_run = io_path(ROOT / repair['source_seal']['run'])
    if source_run == directory.parent or not source_run.is_relative_to(ROOT / 'storage/pipeline_runs'):
        raise UnsafeResume('Repair source must be another original run in this project')
    validate_input_lock(ROOT, repair['source_seal']['input_lock'])
    validate_input_lock(ROOT, repair['source_seal']['files'])
    candidate = parse_candidate_record(repair['candidate'])
    source = repair['source_context']
    receipt = repair['source_receipt']
    capture = CandidateCapture(SimpleNamespace(context=source, identity=candidate.binding.identity), receipt)
    capture.observe(build_choice_catalog(source), candidate.parsed_response)
    if capture.record != candidate:
        raise UnsafeResume('Repair inheritance differs from its original source receipt')
    frozen = repair['freeze']
    authority = conn.execute('SELECT payload,digest FROM repair_scope_binding WHERE packet_sha256=?',
                             (base_identity.packet_sha256,)).fetchone()
    if authority is None or json.loads(authority[0]) != frozen or stable_sha256(frozen) != authority[1]:
        raise UnsafeResume('Repair requires its original database-bound scope freeze')
    proof_file = directory / 'analysis_candidate_reuse' / (repair['reuse_proof']['proof_id'] + '.json')
    if _read(proof_file) != repair['reuse_proof']:
        raise UnsafeResume('Repair original reuse proof export changed')
    request = build_delta_request(frozen, candidate, repair['reuse_proof'], base, observed_at=frozen['frozen_at'])
    expected = _artifact(base, request, frozen, repair['reuse_proof'], candidate, source, receipt, repair['source_seal'])
    actual = {k: v for k, v in artifact.items() if k != 'artifact_id'}
    if (actual != expected or artifact.get('artifact_id', stable_sha256(actual)) != stable_sha256(actual)
            or _packet_identity(expected, base_identity.model_dump(mode='json')) != identity):
        raise UnsafeResume('Repair actual packet, prompt, schema or inherited provenance changed')
    return artifact


def bind_registration(conn, identity, context_binding, directory):
    """Called by the original packet-registration transaction, before commit."""
    directory = io_path(directory)
    path = directory / 'projection_candidates' / (context_binding['artifact_id'] + '.json')
    artifact = _read(path)
    if stable_sha256(artifact) != context_binding['artifact_id']:
        raise UnsafeResume('Repair registration archive changed')
    _verify_artifact(directory, identity, artifact, conn)
    base = artifact['repair']['freeze']['scope']['target_base_identity']
    old = _row(conn, base_work=base['work_item_id'])
    payload = {'version': VERSION, 'base_identity': base, 'repair_identity': identity.model_dump(mode='json'),
        'artifact_id': context_binding['artifact_id'], 'freeze_id': artifact['repair']['freeze']['freeze_id']}
    if old is not None:
        if old != payload:
            raise UnsafeResume('A registered repair cannot reset or replace its original identity')
        return
    base_work = conn.execute('SELECT receipt FROM work_item WHERE id=?', (base['work_item_id'],)).fetchone()
    if (base_work is None or base_work[0] is not None
            or conn.execute('SELECT 1 FROM experiment_call WHERE work_id=?', (base['work_item_id'],)).fetchone()):
        raise UnsafeResume('Repair registration must precede any base receipt or managed call')
    if (directory.parent / 'provider').exists() or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_binding'").fetchone():
        raise UnsafeResume('This repair ingress supports only the explicit offline exchange')
    conn.execute('CREATE TABLE IF NOT EXISTS analysis_repair_binding '
        '(base_work TEXT PRIMARY KEY,repair_work TEXT UNIQUE NOT NULL,payload TEXT NOT NULL,digest TEXT NOT NULL)')
    conn.execute('INSERT INTO analysis_repair_binding VALUES(?,?,?,?)',
        (base['work_item_id'], identity.work_item_id, encoded(payload), stable_sha256(payload)))


def load_context(directory, identity, packet, artifact):
    directory = io_path(directory)
    with closing(sqlite3.connect(readonly_uri(directory / 'session.sqlite'), uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        bound = _row(conn, repair_work=identity.work_item_id)
        if bound is None or bound['repair_identity'] != identity.model_dump(mode='json') or bound['artifact_id'] != artifact['artifact_id']:
            raise UnsafeResume('Repair context lacks its original registration authority')
        if packet.model_dump(mode='json') != artifact['canonical_packet']:
            raise UnsafeResume('Repair packet differs from its original registered context')
        return _verify_artifact(directory, identity, artifact, conn)


def prepare(pipeline, base_packet_sha256, source):
    """Trusted controller action; caller holds interface.lock, never a send."""
    from finresearch.workflow.candidates.context_repair import load_scope, _scope_record, _observe, _preflight_record, _sources
    pipeline._check_profile()
    pipeline.session._check_inputs()
    pending = pipeline.status().get('pending')
    if pending is None:
        raise UnsafeResume('Repair requires an actual pending analysis request')
    with pipeline.session.store.transaction() as conn:
        existing = _row(conn, repair_work=pending['identity']['work_item_id']) or _row(conn, base_work=pending['identity']['work_item_id'])
    if existing is not None:
        if existing['base_identity']['packet_sha256'] != base_packet_sha256:
            raise UnsafeResume('Repair cannot rebind another original base')
        prepared = pipeline.assembler.load(existing['repair_identity']['work_item_id'])
        if prepared.context['repair']['source_seal']['run'] != source.directory.relative_to(ROOT).as_posix():
            raise UnsafeResume('An existing repair cannot change its original source run')
        return prepared
    if pending['identity']['packet_sha256'] != base_packet_sha256:
        raise UnsafeResume('Repair base is not the actual pending request')
    snapshot, clock = _observe(pipeline, pending['identity'])
    frozen = _scope_record(pipeline, base_packet_sha256)
    check = _preflight_record(frozen, pipeline, snapshot, clock)
    if not check['fits_snapshot']:
        raise UnsafeResume('Repair registration resources refused: ' + ','.join(check['errors']))
    frozen = load_scope(pipeline, base_packet_sha256,
        source_session=source.session, source_assembler=source.assembler)
    proof = _read(pipeline.session.directory / 'analysis_candidate_reuse' / (frozen['scope']['request']['reuse_proof_id'] + '.json'))
    candidate, source_context, receipt, base = _sources(proof, source.session, source.assembler, pipeline)
    snapshot, clock = _observe(pipeline, pending['identity'])
    if not _preflight_record(frozen, pipeline, snapshot, clock)['fits_snapshot']:
        raise UnsafeResume('Repair resources changed during registration preparation')
    request = build_delta_request(frozen, candidate, proof, base, observed_at=clock['observed_at'])
    seal = _source_seal(source, candidate, source_context, receipt)
    artifact = _artifact(base, request, frozen, proof, candidate, source_context, receipt, seal)
    identifier = stable_sha256(artifact)
    atomic_artifact(pipeline.session.directory / 'projection_candidates' / (identifier + '.json'), encoded(artifact))
    atomic_artifact(pipeline.session.directory / 'analysis_messages' / (request['prompt_sha256'] + '.json'), encoded(request['messages']))
    packet = pipeline.session.codec.packet.model_validate(artifact['canonical_packet'])
    pipeline.session.register_packet(packet, prompt_sha256=request['prompt_sha256'], schema_sha256=request['schema_sha256'],
        model_config_sha256=pending['identity']['model_config_sha256'], interpretation_sha256=interpretation(identifier),
        context_binding={'wire': WIRE, 'artifact_id': identifier})
    return pipeline.assembler.load(packet.work_item_id)


def guard_call(session, identity):
    """No reset/retry: original budget still reserves and settles this one work."""
    with session.store.transaction() as conn:
        superseded, bound = _row(conn, base_work=identity.work_item_id), _row(conn, repair_work=identity.work_item_id)
    if superseded is not None:
        raise UnsafeResume('An explicitly superseded base request cannot be called')
    if bound is None:
        return None
    if session.runtime.live_enabled:
        raise UnsafeResume('Repair ingress is offline-only; no implicit LIVE migration')
    from finresearch.workflow.analysis.context_analysis import load_context as registered_context
    _, packet = session._packet(identity.work_item_id)
    context = registered_context(session.directory, identity, packet)
    frozen = context['repair']['freeze']
    import time
    if time.time() >= frozen['expires_at']:
        raise UnsafeResume('Original repair deadline expired; no fresh call')
    session.research_control.check_time()
    # A reliable receipt is handled by the original coordinator before this
    # guard. A prior unstarted reservation is not a new repair authorization.
    if session.batch_calls._binding(identity.work_item_id) is None:
        from finresearch.workflow.candidates.context_repair import _preflight_record
        clock = {**session.research_control.time_snapshot(), 'observed_at': time.time()}
        target = SimpleNamespace(batch=session.batch_calls.batch, session=session,
            envelope={'maximum_response_utf8_bytes': frozen['scope']['request']['limits']['maximum_delta_utf8_bytes'],
                      'maximum_output_tokens': frozen['scope']['request']['limits']['maximum_output_tokens']},
            limits=session.research_control.limits)
        check = _preflight_record(frozen, target, target.batch.snapshot(), clock)
        if not check['fits_snapshot']:
            raise UnsafeResume('Original repair resource snapshot refused: ' + ','.join(check['errors']))
    return frozen['scope']['request']['limits']['maximum_output_tokens']


def decode(prepared, context, raw_text, *, diagnostics=None, composition_observer=None):
    """Actual raw delta -> derived choices -> original full financial decoder."""
    from finresearch.workflow.analysis.context_analysis import _strict_json, decode_context
    from finresearch.workflow.analysis.analysis_diagnostics import diagnostic_scope
    from finresearch.workflow.candidates.context_repair import check_delta_scope
    repair = context['repair']
    base = repair['base_context']
    candidate = parse_candidate_record(repair['candidate'])
    with diagnostic_scope(diagnostics, 'JSON_SYNTAX'):
        parsed = _strict_json(raw_text)
    if diagnostics is not None:
        with diagnostic_scope(diagnostics, 'INTERNAL_ERROR'):
            diagnostics.inspect_wire(parsed, context['projection']['schema'])
    with diagnostic_scope(diagnostics, 'WIRE_SHAPE'):
        check_delta_scope(repair['freeze']['scope'], base, raw_text)
    with diagnostic_scope(diagnostics, 'BUSINESS_CONTRACT'):
        composition = compose_delta(repair['freeze']['scope'], candidate, repair['reuse_proof'], base, raw_text)
    if composition_observer is not None:
        composition_observer(composition)
    with diagnostic_scope(diagnostics, 'REFERENCE_BINDING'):
        response, mapping, uses, bounds = decode_context(
            prepared.packet.model_copy(update={'work_item_id': base['canonical_packet']['work_item_id']}),
            base, encoded(composition['composed_response']))
    value = response.model_dump(mode='json')
    value['proposal'].update(packet_sha256=prepared.identity.packet_sha256,
        input_revision=prepared.packet.input_revision, operation_id=prepared.operation_id)
    response = AnalysisResponseQuality.model_validate(value)
    origins = {'kind': 'CONTEXT_REPAIR_COMPOSITION', 'wire_contract': WIRE,
        'raw_delta_sha256': composition['delta_raw_sha256'], 'composition_id': composition['composition_id'],
        'source': composition['source'], 'base_identity': composition['target_base_identity'],
        'repair_identity': prepared.identity.model_dump(mode='json'), 'origins': composition['origins'],
        'protected_checks': composition['protected_checks'], 'removed_roots': composition['removed_roots']}
    mapping = tuple({**m, 'input_origin': 'DERIVED_REPAIR_COMPILER_INPUT'} if m.get('kind') == 'CONTEXT_WIRE' else m for m in mapping)
    return response, (origins, *mapping), uses, bounds, base
