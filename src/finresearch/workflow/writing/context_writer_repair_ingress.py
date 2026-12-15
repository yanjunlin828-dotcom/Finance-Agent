"""One explicit offline writer delta, using the original author slot and C6.

The old freeze and request remain audit facts. Registration and the effective
writer identity share the original packet transaction. Inherited paragraphs are
compiler input, never relabelled as a supplier's complete response.
"""
import copy
from dataclasses import dataclass
import hashlib
import json
from contextlib import closing
import sqlite3
import time
from types import SimpleNamespace

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import PacketIdentity
from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.storage.sqlite_uri import readonly_uri
from finresearch.workflow.writing.context_writer import PreparedContextArticle, _check_prepared
from finresearch.workflow.orchestration.session_executor import atomic_artifact, validate_input_lock

WIRE = 'CONTEXT_WRITER_DELTA_1'
VERSION = 'context-writer-repair-ingress-1'
ROOT = io_path(__file__).parents[4]


@dataclass(frozen=True)
class PreparedWriterRepair(PreparedContextArticle):
    base: PreparedContextArticle
    repair: dict
    session_directory: object


def interpretation(artifact_id):
    return stable_sha256({'wire': WIRE, 'version': VERSION, 'artifact_id': artifact_id,
        'acceptance': 'ORIGINAL_COMPLETE_C6_AND_PUBLICATION'})


def _read(path):
    return json.loads(io_path(path).read_text('utf8'))


def _snapshot(prepared):
    return {'identity': prepared.identity.model_dump(mode='json'),
        'packet': prepared.packet.model_dump(mode='json'), 'messages': prepared.messages,
        'measurement': prepared.measurement, 'context_artifact': prepared.context_artifact}


def _restore(data):
    from finresearch.contracts.quality_v1 import WriterPacketQuality
    prepared = PreparedContextArticle('READY', WriterPacketQuality.model_validate(data['packet']),
        data['messages'], PacketIdentity.model_validate(data['identity']),
        data['measurement'], data['context_artifact'])
    _check_prepared(prepared)
    return prepared


def _row(conn, *, base_work=None, repair_work=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='writer_repair_binding'").fetchone():
        return None
    key, value = ('base_work', base_work) if base_work is not None else ('repair_work', repair_work)
    row = conn.execute('SELECT base_work,repair_work,payload,digest FROM writer_repair_binding WHERE '+key+'=?', (value,)).fetchone()
    if row is None: return None
    data = json.loads(row[2])
    if (stable_sha256(data) != row[3] or data['base_identity']['work_item_id'] != row[0]
            or data['repair_identity']['work_item_id'] != row[1] or data['version'] != VERSION):
        raise UnsafeResume('Original writer repair registration changed')
    for field, work in [('base_identity', row[0]), ('repair_identity', row[1])]:
        entry = conn.execute('SELECT payload,digest FROM packet_manifest WHERE work_id=?', (work,)).fetchone()
        registration = json.loads(entry[0]) if entry else None
        if (registration is None or stable_sha256(registration) != entry[1]
                or registration['identity'] != data[field] or data[field]['role'] != 'WRITER'):
            raise UnsafeResume('Writer repair registration differs from its original packets')
        if field == 'repair_identity' and registration.get('context_binding') != {'wire': WIRE, 'artifact_id': data['artifact_id']}:
            raise UnsafeResume('Writer delta interpretation binding changed')
    return data


def effective_freeze(conn, original):
    """Resolve one actual registration; never change article_artifact.freeze."""
    row = _row(conn, base_work=original['work_item_id'])
    if row is None: return original
    if row['base_identity'] != original:
        raise UnsafeResume('Writer repair does not descend from the original author freeze')
    return row['repair_identity']


def _seal_source(source, candidate, prepared, receipt):
    directory = io_path(source.session.directory)
    files = [directory/'session.sqlite', directory/'writer_candidates'/(candidate['candidate_id']+'.json'),
        directory/'author_messages'/(prepared.identity.prompt_sha256+'.json'),
        directory/source.session.store.packet(prepared.identity.work_item_id)['relative_path']]
    if (directory/'c5_artifact.json').exists():
        files.append(directory/'c5_artifact.json')
    if (directory/'pipeline_author.json').exists():
        files.extend([directory/'pipeline_author.json', directory/'author_handoffs'/(
            _read(directory/'pipeline_author.json')['binding']['c5_artifact_id']+'.json')])
    with task_lock(source.session.lock_path):
        source.session._check_inputs()
        if (_read(files[1]) != candidate or _read(files[2]) != prepared.messages
                or source.session.store.work(prepared.identity.work_item_id)['receipt'] != receipt):
            raise UnsafeResume('Writer source changed before sealing')
        for path in files:
            if not path.is_relative_to(ROOT/'storage'):
                raise UnsafeResume('Writer inheritance requires an original source inside project storage')
        return {'directory': directory.relative_to(ROOT).as_posix(),
            'files': {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            'input_lock': source.session.store.task()['manifest']['input_lock']}


def _verify(directory, artifact, conn, *, rebuild=False):
    from finresearch.workflow.writing.context_writer_candidates import capture
    from finresearch.workflow.writing.context_writer_repair import build_request
    repair = artifact['repair']
    if repair['version'] != VERSION or repair['offline_only'] is not True:
        raise UnsafeResume('Unknown writer repair contract')
    base, source = _restore(repair['base']), _restore(repair['source_prepared'])
    base_id = base.identity.model_dump(mode='json')
    validate_input_lock(ROOT, repair['source_seal']['input_lock'])
    validate_input_lock(ROOT, repair['source_seal']['files'])
    manifest = json.loads(conn.execute('SELECT manifest FROM task WHERE id=1').fetchone()[0])
    validate_input_lock(ROOT, manifest['input_lock'])
    marker = _read(directory/'pipeline_author.json')
    if ({k: marker[k] for k in ('identity','packet','messages','measurement')} !=
            {k: repair['base'][k] for k in ('identity','packet','messages','measurement')}
            or _read(directory/'author_handoffs'/(marker['binding']['c5_artifact_id']+'.json')) != base.context_artifact):
        raise UnsafeResume('Writer repair semantic base differs from original C5 and author marker')
    row = conn.execute("SELECT payload,digest FROM article_artifact WHERE name='freeze'").fetchone()
    if row is None or json.loads(row[0]) != base_id or row[1] != stable_sha256(base_id):
        raise UnsafeResume('Writer repair requires its original immutable author freeze')
    head = conn.execute('SELECT frozen,revision FROM research_head WHERE id=1').fetchone()
    if head is None or head[0] != 1 or head[1] != base.identity.input_revision:
        raise UnsafeResume('Writer repair requires the same actually frozen research head')
    registration = conn.execute('SELECT payload,digest FROM packet_manifest WHERE work_id=?', (base.identity.work_item_id,)).fetchone()
    registered = json.loads(registration[0]) if registration else None
    if (registered is None or stable_sha256(registered) != registration[1] or registered['identity'] != base_id
            or _read(directory/registered['relative_path']) != repair['base']['packet']):
        raise UnsafeResume('Writer repair original complete packet changed')
    frozen = repair['freeze']
    authority = conn.execute('SELECT payload,digest FROM writer_repair_scope_binding WHERE packet_sha256=?', (base.identity.packet_sha256,)).fetchone()
    if (authority is None or json.loads(authority[0]) != frozen or authority[1] != stable_sha256(frozen)
            or _read(directory/'writer_repair_scopes'/(base.identity.packet_sha256+'.json')) != frozen):
        raise UnsafeResume('Writer delta lacks original scope database authority')
    if (capture(source, repair['source_receipt']) != repair['candidate']
            or frozen['compiled_request'] != repair['request']):
        raise UnsafeResume('Writer delta source receipt or compiled request changed')
    # The source DB is sealed as original bytes, not copied into this task.
    source_dir = ROOT/repair['source_seal']['directory']
    with closing(sqlite3.connect(readonly_uri(source_dir/'session.sqlite'), uri=True)) as src:
        raw_receipt = src.execute('SELECT receipt FROM work_item WHERE id=?', (source.identity.work_item_id,)).fetchone()
        if raw_receipt is None or json.loads(raw_receipt[0]) != repair['source_receipt']:
            raise UnsafeResume('Writer inherited receipt is not the actual source receipt')
    request = repair['request']
    if rebuild and build_request(frozen['scope'], repair['candidate'], source,
            repair['source_receipt'], base) != request:
        raise UnsafeResume('Writer delta request differs from exact source/target reconstruction')
    packet = copy.deepcopy(repair['base']['packet'])
    packet['work_item_id'] = 'repair-writer-' + frozen['scope']['scope_id'].removeprefix('writer-repair-scope-')
    if artifact['packet'] != packet or frozen['scope']['target_identity'] != base_id:
        raise UnsafeResume('Writer delta can change transport identity only, not C5 research')
    return base, request


def bind_registration(conn, identity, context_binding, directory):
    """Validate and register in the original packet transaction, or roll it back."""
    directory = io_path(directory)
    artifact = _read(directory/'writer_repair_inputs'/(context_binding['artifact_id']+'.json'))
    if stable_sha256(artifact) != context_binding['artifact_id']:
        raise UnsafeResume('Writer delta archive changed')
    base, request = _verify(directory, artifact, conn, rebuild=True)
    expected = {**base.identity.model_dump(mode='json'), 'work_item_id': artifact['packet']['work_item_id'],
        'packet_sha256': stable_sha256(artifact['packet']), 'prompt_sha256': request['prompt_sha256'],
        'schema_sha256': request['schema_sha256'], 'interpretation_sha256': interpretation(context_binding['artifact_id'])}
    if identity.model_dump(mode='json') != expected:
        raise UnsafeResume('Writer delta actual registration does not match its compiled request')
    payload = {'version': VERSION, 'base_identity': base.identity.model_dump(mode='json'),
        'repair_identity': expected, 'artifact_id': context_binding['artifact_id']}
    old = _row(conn, base_work=base.identity.work_item_id)
    if old is not None:
        if old != payload: raise UnsafeResume('Writer delta cannot reset its original registration')
        return
    if time.time() >= artifact['repair']['freeze']['expires_at']:
        raise UnsafeResume('Writer scope expired before registration')
    if ((directory.parent/'provider').exists() or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_binding'").fetchone()):
        raise UnsafeResume('Writer repair registration is offline-only')
    work = conn.execute('SELECT receipt FROM work_item WHERE id=?', (base.identity.work_item_id,)).fetchone()
    if (work is None or work[0] is not None or conn.execute('SELECT 1 FROM experiment_call WHERE work_id=?', (base.identity.work_item_id,)).fetchone()
            or conn.execute("SELECT 1 FROM article_artifact WHERE name IN ('draft','validation','failure','publication','resource_stop')").fetchone()):
        raise UnsafeResume('Writer delta cannot revive a consumed or failed original author slot')
    conn.execute('CREATE TABLE IF NOT EXISTS writer_repair_binding '
        '(base_work TEXT PRIMARY KEY,repair_work TEXT UNIQUE NOT NULL,payload TEXT NOT NULL,digest TEXT NOT NULL)')
    conn.execute('INSERT INTO writer_repair_binding VALUES(?,?,?,?)',
        (base.identity.work_item_id, identity.work_item_id, encoded(payload), stable_sha256(payload)))


def load(assembler, base):
    s = assembler.session
    with s.store.transaction() as conn:
        row = _row(conn, base_work=base.identity.work_item_id)
        if row is None: return base
        artifact = _read(s.directory/'writer_repair_inputs'/(row['artifact_id']+'.json'))
        if stable_sha256(artifact) != row['artifact_id']:
            raise UnsafeResume('Writer delta archive differs from registered authority')
        checked_base, request = _verify(s.directory, artifact, conn)
    if checked_base != base: raise UnsafeResume('Writer delta C5 is no longer current')
    identity, raw = s.read_packet_artifact(row['repair_identity']['work_item_id'])
    if identity.model_dump(mode='json') != row['repair_identity'] or raw != artifact['packet']:
        raise UnsafeResume('Writer delta actual packet changed')
    messages = _read(s.directory/'author_messages'/(identity.prompt_sha256+'.json'))
    if messages != request['messages']: raise UnsafeResume('Writer delta original messages changed')
    return PreparedWriterRepair('READY', s.codec.writer_packet.model_validate(raw), messages, identity,
        request['measurement'], base.context_artifact, base, artifact['repair'], s.directory)


def prepare(pipeline, packet_sha256, source):
    from finresearch.workflow.writing import context_writer_repair_store as scopes
    pending = pipeline.status().get('pending')
    if pending is None: raise UnsafeResume('Writer repair requires its actual pending request')
    base = pipeline.author.load_base()
    if base.identity.packet_sha256 != packet_sha256: raise UnsafeResume('Writer repair base identity changed')
    with pipeline.session.store.transaction() as conn:
        existing = _row(conn, base_work=base.identity.work_item_id)
    if existing is not None:
        prepared = load(pipeline.author, base)
        if prepared.repair['freeze']['source'] != scopes._source_binding(source):
            raise UnsafeResume('Writer repair cannot replace its original source')
        return prepared
    values = scopes._observe(pipeline, base.identity.model_dump(mode='json'))
    frozen = scopes._read(pipeline, packet_sha256)
    if not scopes._preflight(frozen, pipeline, *values)['fits_snapshot']:
        raise UnsafeResume('Original writer scope resources no longer hold')
    # The registration transaction below reconstructs the request/scope. Do not
    # repeat the same expensive source/C5 reconstruction in a preliminary load.
    candidate, source_prepared, receipt, actual = scopes._sources(
        SimpleNamespace(source_candidate_id=frozen['scope']['request']['source_candidate_id']), source, pipeline)
    if actual != base: raise UnsafeResume('Writer base changed during registration preparation')
    seal = _seal_source(source, candidate, source_prepared, receipt)
    values = scopes._observe(pipeline, base.identity.model_dump(mode='json'))
    if not scopes._preflight(frozen, pipeline, *values)['fits_snapshot']:
        raise UnsafeResume('Original writer resources changed during registration')
    packet = copy.deepcopy(base.packet.model_dump(mode='json'))
    packet['work_item_id'] = 'repair-writer-' + frozen['scope']['scope_id'].removeprefix('writer-repair-scope-')
    repair = {'version': VERSION, 'offline_only': True, 'base': _snapshot(base), 'freeze': frozen,
        'request': frozen['compiled_request'], 'candidate': candidate, 'source_prepared': _snapshot(source_prepared),
        'source_receipt': receipt, 'source_seal': seal}
    artifact = {'packet': packet, 'repair': repair}
    identifier = stable_sha256(artifact)
    atomic_artifact(pipeline.session.directory/'writer_repair_inputs'/(identifier+'.json'), encoded(artifact))
    request = frozen['compiled_request']
    atomic_artifact(pipeline.session.directory/'author_messages'/(request['prompt_sha256']+'.json'), encoded(request['messages']))
    pipeline.session.register_packet(pipeline.session.codec.writer_packet.model_validate(packet),
        prompt_sha256=request['prompt_sha256'], schema_sha256=request['schema_sha256'],
        model_config_sha256=base.identity.model_config_sha256, interpretation_sha256=interpretation(identifier),
        context_binding={'wire': WIRE, 'artifact_id': identifier})
    return pipeline.author.load()


def guard_call(session, identity):
    with session.store.transaction() as conn:
        old = _row(conn, base_work=identity.work_item_id)
        bound = _row(conn, repair_work=identity.work_item_id)
    if old is not None: raise UnsafeResume('An explicitly superseded full writer request cannot be called')
    if bound is None: return None
    if session.runtime.live_enabled or (session.directory.parent/'provider').exists():
        raise UnsafeResume('Writer delta ingress is offline-only')
    artifact = _read(session.directory/'writer_repair_inputs'/(bound['artifact_id']+'.json'))
    if stable_sha256(artifact) != bound['artifact_id']: raise UnsafeResume('Writer delta archive changed')
    frozen = artifact['repair']['freeze']
    if time.time() >= frozen['expires_at']: raise UnsafeResume('Original writer repair deadline expired')
    session.research_control.check_time()
    with session.store.transaction() as conn:
        _verify(session.directory, artifact, conn)
    if session.batch_calls._binding(identity.work_item_id) is None:
        from finresearch.workflow.writing.context_writer_repair_store import _preflight
        target = SimpleNamespace(batch=session.batch_calls.batch, session=session,
            limits=session.research_control.limits, envelope={
                'maximum_response_utf8_bytes': frozen['scope']['request']['limits']['maximum_delta_utf8_bytes'],
                'maximum_output_tokens': frozen['scope']['request']['limits']['maximum_output_tokens']})
        clock = {**session.research_control.time_snapshot(), 'observed_at': time.time()}
        check = _preflight(frozen, target, target.batch.snapshot(), session.research_control.budget.snapshot(), clock)
        if not check['fits_snapshot']: raise UnsafeResume('Writer delta frozen resources refused: '+','.join(check['errors']))
    return frozen['scope']['request']['limits']['maximum_output_tokens']


def checked(prepared):
    if type(prepared) is not PreparedWriterRepair: raise ValueError('Explicit writer repair adapter required')
    directory = io_path(prepared.session_directory)
    with closing(sqlite3.connect(readonly_uri(directory/'session.sqlite'), uri=True)) as conn:
        row = _row(conn, repair_work=prepared.identity.work_item_id)
        if row is None or row['repair_identity'] != prepared.identity.model_dump(mode='json'):
            raise UnsafeResume('Writer delta lacks actual registration')
        artifact = _read(directory/'writer_repair_inputs'/(row['artifact_id']+'.json'))
        if stable_sha256(artifact) != row['artifact_id']: raise UnsafeResume('Writer delta input archive changed')
        base, request = _verify(directory, artifact, conn)
    if (base != prepared.base or artifact['repair'] != prepared.repair
            or base.context_artifact != prepared.context_artifact
            or artifact['packet'] != prepared.packet.model_dump(mode='json')
            or request['messages'] != prepared.messages or request['measurement'] != prepared.measurement):
        raise UnsafeResume('Writer delta prepared view differs from original registration')
    return base


def decode(prepared, raw_text):
    from finresearch.workflow.writing.context_writer_repair import compose
    from finresearch.workflow.writing.context_writer import decode as decode_base
    # Refuse oversized deltas before any expensive source/C5 reconstruction.
    if type(raw_text) is not str or len(raw_text.encode('utf8')) > prepared.repair['freeze']['scope']['request']['limits']['maximum_delta_utf8_bytes']:
        raise ValueError('Writer delta exceeds frozen byte cap')
    base = checked(prepared)
    repair = prepared.repair
    composition = compose(repair['freeze']['scope'], repair['candidate'], _restore(repair['source_prepared']),
        repair['source_receipt'], base, raw_text)
    draft, projection = decode_base(base, encoded(composition['composed_response']))
    base_draft_sha256 = stable_sha256(draft.model_dump(mode='json'))
    draft = draft.model_copy(update={'final_packet_sha256': prepared.identity.packet_sha256})
    provenance = {'kind': 'CONTEXT_WRITER_REPAIR_COMPOSITION', 'input_origin': composition['input_origin'],
        'wire_contract': WIRE, 'raw_delta_sha256': composition['raw_delta_sha256'],
        'scope_id': composition['scope_id'], 'source_candidate_id': repair['candidate']['candidate_id'],
        'source_receipt_sha256': stable_sha256(repair['source_receipt']),
        'base_identity': base.identity.model_dump(mode='json'), 'repair_identity': prepared.identity.model_dump(mode='json'),
        'origins': composition['origins'], 'protected_checks': composition['protected_checks'],
        'removed_paths': composition['removed_paths'], 'composed_response_sha256': stable_sha256(composition['composed_response']),
        'projected_base_draft_sha256': base_draft_sha256,
        'actual_transport_draft_sha256': stable_sha256(draft.model_dump(mode='json'))}
    return draft, (provenance, *projection)


def validate(prepared, draft):
    from finresearch.workflow.writing.context_writer import validate as validate_base
    base = checked(prepared)
    if draft.final_packet_sha256 != prepared.identity.packet_sha256:
        raise ValueError('Writer repaired draft does not bind its actual delta packet')
    original = draft.model_copy(update={'final_packet_sha256': base.identity.packet_sha256})
    result = validate_base(base, original)
    result['writer_repair_binding'] = {'wire': WIRE, 'scope_id': prepared.repair['freeze']['scope']['scope_id'],
        'base_packet_sha256': base.identity.packet_sha256, 'actual_packet_sha256': prepared.identity.packet_sha256,
        'semantic_certification': False}
    return result
